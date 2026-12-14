# SPDX-License-Identifier: Apache-2.0
"""A deployment that holds something, for the contract test (`tests/test_openapi_contract.py`,
ADR-0031, section 3): `World`, and for each operation that needs more than the document's own
sample, how it is asked (`RECIPES`).

**What a world holds.** Six agents: the triage fixture (it reads FHIR and answers CDS Hooks),
a fixture that writes texts and proposes actions, one whose risk level needs an approval, one
an EHR launches a patient's chart into, the bundled demo agent (it asks a service of its own),
and a copy of the first as a registry would bring it. Everything else is made when an operation
asks for it, through the API as a caller of the right role where a route makes it: decisions
that await review, are automated or run in shadow mode, each with held texts and actions; a
hold, an approval, a key, a connection; an EHR launch; with memberships, an invitation, a
member, a request to join and a round of texts to grade; with the registry and the store, a
claimed namespace with a key, a token and a published version, a verified site with a ticket
and a report, a stored draft, a dataset, a job run to its report and a promotion.

**Who asks.** A caller holds one role, the least that grants the operation's permission
(`ROLE_FOR`, checked against `server/auth.py` `PERMISSIONS`), in the world's organization. A
recipe names another caller only where the route itself asks for more than its permission:
the deployment's operator, an author who may also read inputs, another organization's
administrator (a registry's reviewer never decides on their own organization's claim), a person
of no organization, an EHR launch, a publisher's token.

**Nothing leaves the process.** The EHR, the identity of a name, every agent's service and the
alert webhook are answered here. With sign-in on, each agent's service is live and answers what
the agent's canned file says: canned answers never automate there (`core/policy.py`, the
`canned` cap), and a world holds an automated decision in every mode.

Everything is synthetic.
"""

from __future__ import annotations

import base64
import functools
import hashlib
import itertools
import json
import shutil
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from mendari import Decision, alerts, log_format
from mendari.core import checkpoint
from mendari.core.agent import Agent, load_agent
from mendari.core.audit import AuditStore
from mendari.core.log.integrator import Integrator
from mendari.core.registry import SearchPath
from mendari.core.written import WrittenStore
from mendari.evals import resolve_dataset, written
from mendari.evals.harness import evaluation
from mendari.evals.share import shareable
from mendari.evals.written import WrittenRun
from mendari.hub import archive, evaluations, site_signing, yank
from mendari.hub.site_signing import Site, init_site
from mendari.providers import reach
from mendari.providers.agent import AgentProvider, _match_fixture_response
from mendari.providers.judge import Judge
from mendari.server import smart_check, smart_routes
from mendari.server.app import create_app
from mendari.server.auth import PERMISSIONS, permission_for, person_id
from mendari.standards.fhir_client import FhirClient, GuardedHttp
from tests.conftest import (
    CHART_DIR,
    CLINICAL_DIR,
    DASHBOARD,
    DEMO_AGENT_DIR,
    TRIAGE_DIR,
    encrypt_mode,
    encrypted_store,
    member,
    message,
    signed_in,
)
from tests.support import cds_messages
from tests.support.registry import SCREEN_RULES
from tests.support.triage_records import us_core_triage
from tests.test_action_audit import REFILL
from tests.test_cds_feedback import accepted, feedback
from tests.test_held_texts import LETTER, writing
from tests.test_hub_routes import answered as service_answer
from tests.test_smart import CHART, CLIENT, EHR, ISS, PATIENT, FakeEhr, full_launch
from tests.test_store_improvement import BODIES
from tests.test_written_routes import MINI, PASS, RUBRIC

APP = "https://mendari.test"
IDP = "https://idp.example.org"
ORG = "contract"  # the world's organization: it operates the deployment and reviews the registry
OUTSIDE = "acme"  # another organization: a publisher, whose claims the world's reviewer decides
MODES = ("open", "claims", "memberships", "registry")
TRIAGE = ("mendari-test", "triage")
AGENT = "/".join(TRIAGE)
WRITER = ("mendari-test", "actions-mini")  # it writes texts and proposes actions
CLINICAL = "mendari-test/clinical-review"  # risk level 2: it needs an approval
DEMO = ("mendari", "portal-message-agent")  # it asks a service of its own
SMALL = ("mendari-test", "small")  # what the store's drafts are copied from
PULLED = "acme/inbox"  # as a registry brought it, and as its publisher publishes it
PUBLISHED = {"namespace": "acme", "name": "inbox"}
CRON = "a-cron-secret-of-some-length-0123456789"
CASES = (TRIAGE_DIR / "data" / "test.jsonl").read_text(encoding="utf-8").splitlines()
SMALL_CASES = 20
SHARED_CASES = 120  # a site shares the counts of a run of a hundred cases or more
# The role a caller holds for each permission: the least that grants it, so that an operation
# is never reached only because an administrator may do anything. `person` is any person's.
ROLE_FOR = {
    "read": "viewer",
    "discover": "viewer",
    "receipt": "viewer",
    "read_input": "reviewer",
    "decide": "reviewer",
    "review": "reviewer",
    "outcome": "reviewer",
    "approve": "governance",
    "promote": "governance",
    "evaluate": "admin",
    "admin": "admin",
    "keys": "admin",
    "operate": "admin",
    "label": "labeller",
    "registry_review": "registry_reviewer",
    "author": "agent_author",
    "person": "viewer",
}
assert all(
    permission in PERMISSIONS[role]
    for permission, role in ROLE_FOR.items()
    if permission != "person"
)

Headers = dict[str, str]


def small_copy(base: Path, agent_id: str, cases: int = SMALL_CASES) -> Path:
    """The triage fixture under another id, with the first cases of each dataset only. A store
    and a registry read every byte of a version they are given (for PHI, for cases two sets
    share), and nothing here needs the whole sets: a world stores and publishes dozens."""
    target = base / agent_id.replace("/", "-")
    shutil.copytree(TRIAGE_DIR, target, ignore=shutil.ignore_patterns("data"))
    (target / "data").mkdir()
    for dataset in sorted((TRIAGE_DIR / "data").glob("*.jsonl")):
        kept = dataset.read_text(encoding="utf-8").splitlines()[:cases]
        (target / "data" / dataset.name).write_text("\n".join(kept) + "\n", encoding="utf-8")
    manifest = (target / "agent.yaml").read_text(encoding="utf-8")
    assert manifest.count(f"id: {AGENT}\n") == 1
    renamed = manifest.replace(f"id: {AGENT}\n", f"id: {agent_id}\n")
    (target / "agent.yaml").write_text(renamed, encoding="utf-8")
    return target


@functools.cache
def written_run() -> tuple[Agent, WrittenRun]:
    """A run of the fixture that writes replies, graded by its canned judge: a round's texts."""
    agent = load_agent(MINI)
    judge = Judge(agent, RUBRIC, mode="canned")
    decision = Decision(agent, origin_cap=False)
    return agent, written.run(decision, resolve_dataset(agent, "written"), RUBRIC, judge=judge)


def replayed(provider: AgentProvider, request: httpx.Request) -> httpx.Response:
    """An agent's service, live: it answers what the variant's canned file says of the input."""
    asked = json.loads(request.content)
    canned = provider._mock
    found = None if canned is None else _match_fixture_response(canned, asked["input"])
    return httpx.Response(200, json=service_answer(asked) if found is None else found)


@dataclass
class Publisher:
    """A namespace's publisher: its administrator's headers, its signing key, its token's."""

    boss: Headers
    key: Any
    bearer: Headers


@dataclass
class EvaluatingSite:
    """A site registered with the registry: its id, its administrator's headers, the key it
    made (`public_pem`, `proof`, `key_id`), and what signs its records."""

    id: str
    owner: Headers
    key: dict[str, Any]
    signs: Site


class World:
    """One deployment, what it holds, and who may ask it for what."""

    def __init__(
        self,
        mode: str,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        *,
        target: str | None = None,
    ) -> None:
        self.mode, self.signed_in, self.tmp_path = mode, mode != "open", tmp_path
        self.memberships = mode in ("memberships", "registry")
        self.org = ORG if self.memberships else "default"
        self.db = target if target is not None else tmp_path / "contract.db"
        self.fresh = itertools.count(1)
        self.callers: dict[tuple[Any, ...], Headers] = {}
        self.made: dict[str, Any] = {}  # what is made once and asked for again
        monkeypatch.setenv("MENDARI_PUBLIC_URL", APP)
        if self.signed_in:
            accounts = "memberships" if self.memberships else "claims"
            monkeypatch.setenv("MENDARI_ACCOUNTS", accounts)
            monkeypatch.setenv("MENDARI_OIDC_ISSUER", IDP)
            monkeypatch.setenv("MENDARI_OIDC_CLIENT_ID", "contract")
            monkeypatch.setenv("MENDARI_OPERATOR_ORG", self.org)
            encrypt_mode(monkeypatch)
            self.live_services(monkeypatch)
        if mode == "registry":
            monkeypatch.setenv("MENDARI_REGISTRY", "on")
            monkeypatch.setenv("MENDARI_AGENT_STORE", "on")
            monkeypatch.setenv("MENDARI_REGISTRY_REVIEW_ORG", ORG)
            monkeypatch.setenv(yank.KEY_ENV, base64.b64encode(b"r" * 32).decode())
            monkeypatch.setenv("MENDARI_REGISTRY_LOG_ORIGIN", "test.example/mendari/registry-log")
            monkeypatch.setenv("MENDARI_REGISTRY_LOG_KEY", base64.b64encode(b"l" * 32).decode())
            # The registry's limits are another test's (tests/test_registry_limits.py): here one
            # address asks every operation, many times over.
            monkeypatch.setenv("MENDARI_REGISTRY_RATE_LIMITS", "off")
        # What the scheduled jobs, the signed checkpoint and the alerts need to be on at all.
        monkeypatch.setenv("CRON_SECRET", CRON)
        monkeypatch.setenv(checkpoint.KEY_ENV, base64.b64encode(bytes(range(32))).decode())
        # Release tokens (ADR-0037, section 4): a key made for the contract alone.
        monkeypatch.setenv("MENDARI_RELEASE_KEY", base64.b64encode(bytes(range(1, 33))).decode())
        monkeypatch.setenv("MENDARI_ALERT_WEBHOOK", "https://alerts.example.test/hook")
        # An EHR that launches the chart fixture and is registered to the world's organization.
        monkeypatch.setenv("MENDARI_SMART_CLIENT_ID", CLIENT)
        monkeypatch.setenv("MENDARI_FHIR_ALLOWED_SERVERS", EHR)
        monkeypatch.setenv("MENDARI_SMART_EHRS", f"{ISS}={self.org}:decide")
        self.ehr = FakeEhr()
        to_the_ehr = httpx.MockTransport(self.ehr)
        for module in (smart_routes, smart_check):
            guarded = functools.partial(GuardedHttp, transport=to_the_ehr)
            monkeypatch.setattr(module, "GuardedHttp", guarded)
        reading = functools.partial(FhirClient, transport=to_the_ehr)
        monkeypatch.setattr(smart_routes, "FhirClient", reading)
        # A name is looked up here, and what an organization's connection or the alerts call
        # is answered here.
        fake = httpx.Client(transport=httpx.MockTransport(self.answered), follow_redirects=False)
        monkeypatch.setattr(reach, "public_client", lambda: fake)
        monkeypatch.setattr(reach, "resolve", lambda host, port: ["93.184.216.34"])
        monkeypatch.setattr(alerts, "_post", lambda *sent: (200, None))  # delivered
        if self.signed_in:  # the organization has its record before the server starts
            self.caller("admin")
        self.pulled = load_agent(small_copy(tmp_path / "pulled", PULLED, SHARED_CASES))
        folders = [TRIAGE_DIR, writing(tmp_path), CLINICAL_DIR, CHART_DIR, DEMO_AGENT_DIR]
        folders.append(small_copy(tmp_path / "served", "/".join(SMALL)))
        agents: list[Path | SearchPath] = [*folders, SearchPath(tmp_path / "pulled", "hub")]
        self.app = create_app(db_path=self.db, agents_paths=agents)
        self.doc = self.app.openapi()
        self.client = TestClient(self.app, base_url=APP, follow_redirects=False)

    def __enter__(self) -> World:
        self.client.__enter__()
        return self

    def __exit__(self, *raised: Any) -> None:
        self.client.__exit__(*raised)
        registry = getattr(self.app.state, "registry_store", None)
        if registry is not None:
            registry.close()

    def live_services(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Every agent's service answers, in place of the network (`replayed`)."""
        monkeypatch.setenv("MENDARI_AGENT_URL", "https://agents.example.test/decide")
        monkeypatch.delenv("MENDARI_AGENT_TOKEN", raising=False)
        original = AgentProvider.__init__

        def init(provider: AgentProvider, *args: Any, **kwargs: Any) -> None:
            original(provider, *args, **kwargs)
            answers = httpx.MockTransport(functools.partial(replayed, provider))
            provider._client = httpx.Client(transport=answers)

        monkeypatch.setattr(AgentProvider, "__init__", init)

    def answered(self, request: httpx.Request) -> httpx.Response:
        """What the service of an organization's connection answers, to whatever it is asked."""
        return httpx.Response(200, json=service_answer(json.loads(request.content)))

    # -- who asks ---------------------------------------------------------------------------

    def caller(self, *roles: str, org: str | None = None) -> Headers:
        """The headers of a person who holds `roles` and no other, in the world's organization
        (or `org`). Open mode has no callers: everyone is let in."""
        if not self.signed_in:
            return {}
        key = (roles, org or self.org)
        if key not in self.callers:
            with encrypted_store(self.db) as store:
                if self.memberships:
                    sub = self.sub(*roles, org=org)
                    made = member(store, org=org or self.org, roles=list(roles), sub=sub)
                else:
                    (role,) = roles
                    made = signed_in(store, role=role)
            self.callers[key] = made
        return self.callers[key]

    def sub(self, *roles: str, org: str | None = None) -> str:
        """Who a caller is to the identity provider."""
        return f"{'-'.join(roles)}-of-{org or self.org}"

    def stranger(self, email: str) -> Headers:
        """A person signed in with a verified address, of no organization yet."""
        with encrypted_store(self.db) as store:
            return member(store, org=None, sub=f"stranger-{next(self.fresh)}", email=email)

    def outsider(self) -> Headers:
        """The administrator of an organization of its own, made for the purpose: what it
        registers or claims is not the world's reviewer's own."""
        return self.caller("admin", org=f"outside-{next(self.fresh)}")

    def headers_for(self, method: str, path: str) -> Headers:
        permission = permission_for(method.upper(), path, registry=self.mode == "registry")
        if permission not in ROLE_FOR:  # public, or an EHR launch's own (a recipe names it)
            return {}
        return self.caller(ROLE_FOR[permission])

    def ask(self, who: str | Headers, method: str, url: str, **sent: Any) -> Any:
        """A request of the world's own, as a caller of the role `who` (or with those headers):
        answered under 400, or the world cannot be made."""
        headers = self.caller(who) if isinstance(who, str) else who
        answer = self.client.request(method, url, headers=headers, **sent)
        assert answer.status_code < 400, f"{method} {url}: {answer.status_code} {answer.text[:300]}"
        if "json" not in answer.headers.get("content-type", ""):
            return None
        return answer.json()

    def once(self, name: str, make: Callable[[], Any]) -> Any:
        if name not in self.made:
            self.made[name] = make()
        return self.made[name]

    # -- decisions --------------------------------------------------------------------------

    def decide(self, agent: tuple[str, str], text: str, **query: Any) -> dict[str, Any]:
        url = f"/api/agents/{agent[0]}/{agent[1]}/decide"
        found: dict[str, Any] = self.ask("reviewer", "POST", url, json=message(text), params=query)
        return found

    def decision(self, kind: str) -> dict[str, Any]:
        """A fresh decision of the writing fixture: `automated` (a draft and a contact released
        with it), `pending` (two held texts, a write and a contact held) or `shadow` (the same,
        in shadow mode)."""
        if kind == "automated":
            made = self.decide(WRITER, REFILL)
            assert made["outcome"] == "AUTO", made["outcome"]
            return made
        made = self.decide(WRITER, LETTER, **({"shadow": "true"} if kind == "shadow" else {}))
        assert made["outcome"] == "HUMAN_REVIEW", made["outcome"]
        return made

    def logged(self) -> tuple[str, int]:
        """A decision, and the log integrated over it and signed (ADR-0039) by a turn of the
        integrator, as the server's thread runs it: the decision's id, and the head's size."""

        def made() -> tuple[str, int]:
            decided = str(self.decision("automated")["id"])
            opened = encrypted_store(self.db) if self.signed_in else AuditStore(self.db)
            with opened as store:
                integrator = Integrator(store, LOG_KEY)
                while integrator.turn().more:
                    pass
            head = self.ask("viewer", "GET", "/api/log/head")
            size = log_format.read_head(log_format.read_note(head["note"]).text, "engine").size
            return decided, size

        found: tuple[str, int] = self.once("logged", made)
        return found

    def record(self, decision: dict[str, Any]) -> dict[str, Any]:
        found: dict[str, Any] = self.ask("reviewer", "GET", f"/api/audit/{decision['id']}")
        return found

    def key(self) -> str:
        made = self.ask("admin", "POST", "/api/auth/keys", json={"name": "a key", "role": "viewer"})
        return str(made["id"])

    def hold(self) -> str:
        made = self.ask("governance", "POST", "/api/holds", json={"reason": "a synthetic drill"})
        return str(made["id"])

    def approval(self, route: str = "/api/governance", **more: Any) -> str:
        body = {"agent_id": CLINICAL, "reference": "a synthetic minute", "approver": "a-chair"}
        body.update(more)
        return str(self.ask("governance", "POST", route, json=body)["id"])

    def first(self, url: str) -> str:
        """The id of the first resource a FHIR search answers."""
        return str(self.ask("viewer", "GET", url)["entry"][0]["resource"]["id"])

    def launch(self) -> Headers:
        """A browser the EHR launched the chart fixture in, as `/smart/callback` left it: the
        launch's cookies, taken out of the client so that no other request carries them."""

        def launched() -> Headers:
            done = full_launch(self.client, self.ehr)
            assert done.status_code == 302, done.text
            cookies = "; ".join(f"{name}={value}" for name, value in self.client.cookies.items())
            self.client.cookies.clear()
            return {"cookie": cookies, **DASHBOARD}

        found: Headers = self.once("launch", launched)
        return found

    # -- people (memberships) ---------------------------------------------------------------

    def invitation(self) -> dict[str, Any]:
        """An open invitation to a new address: what the route answered, and the address."""
        email = f"invited-{next(self.fresh)}@example.org"
        body = {"email": email, "roles": ["viewer"]}
        return {**self.ask("admin", "POST", "/api/auth/invitations", json=body), "email": email}

    def person(self) -> str:
        """A person the deployment has a record of, and no more: their id."""
        sub = f"person-{next(self.fresh)}"
        with encrypted_store(self.db) as store:
            store.record_user(issuer=IDP, subject=sub, email=None, name=sub)
        return person_id(IDP, sub)

    def membership(self) -> str:
        """A viewer's membership of the world's organization: its id."""
        person = self.person()
        with encrypted_store(self.db) as store:
            made = store.add_membership(
                org=ORG, roles=["viewer"], created_by="test", user_id=person
            )
        return str(made["id"])

    def access_request(self) -> str:
        """A person's open request to join the world's organization: its id."""
        person = self.person()
        with encrypted_store(self.db) as store:
            return str(store.request_access(user_id=person, org=ORG)["id"])

    def assignment(self) -> str:
        """A text the world's labeller is asked to grade, in a round made for it and a second
        grader: its id."""
        agent, run = written_run()
        self.caller("labeller")
        graders = [person_id(IDP, self.sub("labeller")), person_id(IDP, "a-second-labeller")]
        with encrypted_store(self.db) as store:
            member(store, org=ORG, roles=["labeller"], sub="a-second-labeller")
            rounds = WrittenStore(store)
            made = rounds.create_round(ORG, agent, RUBRIC, run, sample=1, created_by="ops")
            rounds.assign(str(made["round"]), graders, double=1.0)
        return str(self.ask("labeller", "GET", "/api/written/labelling/next")["assignment"])

    # -- the registry -----------------------------------------------------------------------

    def claimant(self, boss: Headers, agent: Agent) -> Publisher:
        """An organization's claim on the namespace of an agent of its own, with a key, a token
        and that agent published: a claim is reviewed with its first publish."""
        namespace = agent.id.split("/")[0]
        claim = {"name": namespace, "display_name": "A publisher (synthetic)"}
        self.ask(boss, "POST", "/api/registry/namespaces", json=claim)
        private, public = archive.generate_key()
        keys = f"/api/registry/namespaces/{namespace}/keys"
        self.ask(boss, "POST", keys, json={"public_pem": public.decode()})
        token = {"namespace": namespace, "name": "ci"}
        minted = self.ask(boss, "POST", "/api/registry/tokens", json=token)
        bearer = {"authorization": f"Bearer {minted['token']}"}
        made = Publisher(boss, archive.load_private_key(private), bearer)
        self.publish(agent, made)
        return made

    def publisher(self) -> Publisher:
        """Another organization's claim on a namespace of its own, approved by the world's
        reviewer: its agent is the triage fixture under the publisher's id."""

        def approved() -> Publisher:
            made = self.claimant(self.caller("admin", org=OUTSIDE), self.pulled)
            decided = {"decision": "approve", "note": "read"}
            review = f"/api/registry/review/namespaces/{PUBLISHED['namespace']}"
            self.ask("registry_reviewer", "POST", review, json=decided)
            return made

        found: Publisher = self.once("publisher", approved)
        return found

    def publish(self, agent: Agent, publisher: Publisher | None = None) -> Agent:
        publisher = publisher or self.publisher()
        namespace, name = agent.id.split("/")
        url = f"/registry/v1/agents/{namespace}/{name}/{agent.version}"
        self.ask(publisher.bearer, "PUT", url, content=archive.build(agent, publisher.key))
        return agent

    def unpublished(self) -> Agent:
        """Another agent of the publisher's namespace, which the registry does not hold yet."""
        name = f"{PUBLISHED['namespace']}/spare-{next(self.fresh)}"
        return load_agent(small_copy(self.tmp_path / "spares", name))

    def spare(self) -> Agent:
        """A version published to be recalled, yanked or deleted: never the one the rest reads."""
        return self.publish(self.unpublished())

    def site(self, *, keyed: bool = True, verified: bool = True) -> EvaluatingSite:
        """An evaluating site another organization registered, with a key and verified by the
        world's reviewer unless said."""
        owner = self.outsider()
        made = self.ask(owner, "POST", "/api/registry/sites", json={"name": "A site (synthetic)"})
        where = self.tmp_path / f"site-{made['id']}"
        key = init_site(made["id"], directory=where)
        if keyed:
            proof = {"public_pem": key["public_pem"], "proof": key["proof"]}
            self.ask(owner, "POST", f"/api/registry/sites/{made['id']}/keys", json=proof)
        if verified:
            decided = {"decision": "approve", "note": "called their CMIO"}
            review = f"/api/registry/review/sites/{made['id']}"
            self.ask("registry_reviewer", "POST", review, json=decided)
        return EvaluatingSite(str(made["id"]), owner, key, Site(where))

    def verified_site(self) -> EvaluatingSite:
        found: EvaluatingSite = self.once("site", self.site)
        return found

    def run(self, screen: str) -> Any:
        """The published agent's run on its test set, its screen on that variant."""

        def ran() -> Any:
            decision = Decision(self.pulled, providers={"screen": screen}, origin_cap=False)
            return evaluation(decision, resolve_dataset(self.pulled, "test"))

        return self.once(f"a run on {screen}", ran)

    def shared(self) -> dict[str, Any]:
        """What a site shares of a run on its own machines (a `mendari.site-report/1`): counts,
        no case."""
        found: dict[str, Any] = shareable(self.run("rules").ledger)
        return found

    def ticket_request(self) -> dict[str, Any]:
        """A site's signed request for a ticket to evaluate the published agent on cases of
        its own: a commitment to bytes no ticket was asked for before."""
        self.publisher()
        site, report = self.verified_site().signs, self.shared()
        fields = {
            "agent": report["agent"],
            "configuration": {slot: used["variant"] for slot, used in report["providers"].items()},
            "remote_consent": report["remote_consent"],
            "commitment": site.commitment(f"synthetic cases {next(self.fresh)}".encode()),
            "n": report["dataset"]["n"],
        }
        return {"record": site.sign(site_signing.TICKET_REQUEST, fields)}

    def ticket(self) -> dict[str, Any]:
        """A ticket issued to the verified site: `{"ticket": ..., "submit_secret": ...}`."""
        issued: dict[str, Any] = self.ask(
            {}, "POST", "/registry/v1/tickets", json=self.ticket_request()
        )
        return issued

    def submission(self) -> dict[str, Any]:
        """A site's signed report under a fresh ticket, and the headers that send it."""
        issued, site = self.ticket(), self.verified_site().signs
        fields = {"ticket": issued["ticket"]["id"], "report": self.shared()}
        bearer = {"authorization": f"Bearer {issued['submit_secret']}"}
        return {"json": site.sign(site_signing.SUBMISSION, fields), "headers": bearer}

    def site_report(self) -> str:
        """A report the verified site shared of the published agent: its id."""

        def sent() -> str:
            signed = self.submission()
            url = f"/registry/v1/agents/{PULLED}/{self.pulled.version}/reports"
            return str(self.ask(signed["headers"], "POST", url, json=signed["json"])["id"])

        found: str = self.once("report", sent)
        return found

    def signed_evaluation(self) -> dict[str, Any]:
        """The publisher's evaluation of the published agent, signed with the namespace's key:
        of a configuration that asks an agent's service, which the registry keeps as claimed (one
        it could run itself it takes only where it does run them)."""
        key = self.publisher().key
        found: dict[str, Any] = evaluations.build(self.pulled, self.run("agent"), key=key)
        return found

    def evaluation(self) -> str:
        """An evaluation the publisher sent of the published agent: its id."""

        def signed() -> str:
            url = f"/registry/v1/agents/{PULLED}/{self.pulled.version}/evaluations"
            record = self.signed_evaluation()
            return str(self.ask(self.publisher().bearer, "POST", url, json=record)["id"])

        found: str = self.once("evaluation", signed)
        return found

    # -- the agent store --------------------------------------------------------------------

    def author_key(self, org: str = ORG) -> Any:
        """The key an organization signs its versions with, registered once by its
        administrator."""

        def registered() -> Any:
            private, public = archive.generate_key()
            boss = self.caller("admin", org=org)
            self.ask(boss, "POST", "/api/store/keys", json={"public_pem": public.decode()})
            return archive.load_private_key(private)

        return self.once(f"the author key of {org}", registered)

    def signed_archive(self, org: str = ORG) -> bytes:
        """A version of an organization's own, signed and not stored yet."""
        folder = small_copy(self.tmp_path / "authored", f"{org}/inbox-{next(self.fresh)}")
        return archive.build(load_agent(folder), self.author_key(org))

    def draft(self, who: str | Headers = "agent_author") -> tuple[str, str]:
        """A copy of the small agent in the organization's store: its name and digest."""
        name = f"copy-{next(self.fresh)}"
        body = {"agent": "/".join(SMALL), "name": name}
        made = self.ask(who, "POST", "/api/store/copies", json=body)
        return name, str(made["digest"])

    def a_draft(self) -> tuple[str, str]:
        """A draft that is only read: the same one each time."""
        found: tuple[str, str] = self.once("draft", self.draft)
        return found

    def upload(self) -> tuple[Headers, str, bytes]:
        """An upload begun for an archive, by an author of an organization of its own (an
        organization has few under way at a time): the author, the upload's id, the archive."""
        org = f"outside-{next(self.fresh)}"
        author, data = self.caller("agent_author", org=org), self.signed_archive(org)
        begun = {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}
        return (
            author,
            str(self.ask(author, "POST", "/api/store/uploads", json=begun)["upload"]),
            data,
        )

    def dataset(self, digest: str) -> str:
        """Eight of the triage fixture's test cases, kept as the organization's dataset."""
        body = {"name": f"sample-{next(self.fresh)}", "version": digest}
        body["content"] = "\n".join(CASES[:8]) + "\n"
        return str(self.ask("agent_author", "POST", "/api/store/datasets", json=body)["id"])

    def job(self, **body: Any) -> dict[str, Any]:
        made: dict[str, Any] = self.ask("agent_author", "POST", "/api/store/jobs", json=body)
        return made

    def finished(self, job: dict[str, Any]) -> dict[str, Any]:
        """The job, advanced until it is done."""
        for _ in range(100):
            if job["state"] in ("done", "failed"):
                break
            job = self.ask("agent_author", "POST", f"/api/store/jobs/{job['id']}/advance")
        assert job["state"] == "done", job
        return job

    def compared(self) -> dict[str, str]:
        """A draft and the agent it was copied from, each run on the same dataset: the jobs."""

        def ran() -> dict[str, str]:
            _, digest = self.a_draft()
            cases = {"id": self.dataset(digest)}
            draft = self.finished(self.job(version=digest, dataset=cases))
            current = self.finished(self.job(agent="/".join(SMALL), dataset=cases))
            return {"draft": str(draft["id"]), "current": str(current["id"])}

        found: dict[str, str] = self.once("compared", ran)
        return found

    def reported(self) -> tuple[str, str]:
        """A fresh draft run on a dataset to its report: the draft's digest, the report's id."""
        _, digest = self.draft()
        job = self.finished(self.job(version=digest, dataset={"id": self.dataset(digest)}))
        return digest, str(job["report_id"])

    def promotion(self) -> str:
        digest, report = self.reported()
        body = {"version": digest, "reports": [report], "reference": "CAB-2026-11"}
        return str(self.ask("governance", "POST", "/api/store/promotions", json=body)["id"])

    def reader(self) -> Headers:
        """An author who may also read inputs: what building from reviewers' corrections asks."""
        return self.caller("agent_author", "reviewer")

    def corrected(self) -> tuple[str, str]:
        """Three decisions of the small agent a reviewer corrected, and a draft copied from it
        by an author who may read them: the draft's name and digest."""

        def reviewed() -> tuple[str, str]:
            for text, label in zip(BODIES, ("front_desk", "billing", "nurse"), strict=True):
                decided = self.decide(SMALL, text)
                body = {"final_label": label, "reviewer": "a-reviewer", "note": "checked"}
                self.ask("reviewer", "POST", f"/api/review/{decided['id']}", json=body)
            return self.draft(self.reader())

        found: tuple[str, str] = self.once("corrected", reviewed)
        return found

    def improvement(self) -> tuple[str, str]:
        """The dataset built from those corrections for the draft: the draft's digest, its id."""

        def built() -> tuple[str, str]:
            name, digest = self.corrected()
            url = f"/api/store/agents/{ORG}/{name}/improvement"
            return digest, str(self.ask(self.reader(), "POST", url, json={"version": digest})["id"])

        found: tuple[str, str] = self.once("improvement", built)
        return found


Recipe = Callable[[World], dict[str, Any]]
# How an operation is asked, where the document's own sample is not enough: what goes in its
# path (`path`), its query (`query`) and its body (`json`, or `content` as bytes), and who asks
# where it is not a caller of the operation's own permission (`headers`).
RECIPES: dict[str, Recipe] = {}
# What cannot answer under 400 here, and why: by operation. Nothing, today.
UNREACHED: dict[str, str] = {}


def recipe(*operations: str) -> Callable[[Recipe], Recipe]:
    def register(made: Recipe) -> Recipe:
        for operation in operations:
            RECIPES[operation] = made
        return made

    return register


def named(names: tuple[str, str]) -> dict[str, str]:
    return dict(zip(("namespace", "name"), names, strict=True))


# -- decisions, their review and what follows ---------------------------------------------------


@recipe("GET /api/audit/{decision_id}", "GET /api/audit/{decision_id}/fhir")
def _record(world: World) -> dict[str, Any]:
    return {"path": {"decision_id": world.decision("pending")["id"]}}


# -- the log (ADR-0039) ----------------------------------------------------------------------------

LOG_KEY = bytes(range(32))  # the log's key: an Ed25519 seed, the contract's own


@recipe("GET /api/log/archive", "GET /api/log/head", "GET /api/log/keys", "GET /api/log/stream")
def _logged(world: World) -> dict[str, Any]:
    world.logged()
    return {}


@recipe("GET /api/log/receipts/{decision_id}")
def _log_receipt(world: World) -> dict[str, Any]:
    return {"path": {"decision_id": world.logged()[0]}}


@recipe("GET /api/log/proof/consistency")
def _consistency(world: World) -> dict[str, Any]:
    return {"query": {"from": 1, "to": world.logged()[1]}}


@recipe("GET /api/log/tile/{path}")
def _tile(world: World) -> dict[str, Any]:
    return {"path": {"path": f"0/000.p/{world.logged()[1]}"}}


@recipe("GET /api/workflow-runs/{decision_id}")
def _workflow_run(world: World) -> dict[str, Any]:
    return {"path": {"decision_id": world.decision("automated")["id"]}}


@recipe("POST /api/review/{decision_id}")
def _review(world: World) -> dict[str, Any]:
    """Confirming a decision that holds two texts and two actions, each given its answer."""
    held = world.record(world.decision("pending"))
    waiting = [action["id"] for action in held["actions"] if action["disposition"] == "held"]
    body = {
        "final_label": held["recommendation"],
        "reviewer": "a-reviewer",
        "note": "A synthetic note.",
        "texts": {text["name"]: "release" for text in held["outputs"]},
        "release_actions": waiting[:1],
        "deny_actions": waiting[1:],
    }
    return {"path": {"decision_id": held["id"]}, "json": body}


@recipe("POST /api/audit/{decision_id}/outcome")
def _outcome(world: World) -> dict[str, Any]:
    made = world.decision("automated")
    return {"path": {"decision_id": made["id"]}, "json": {"final_label": "refill", "source": "ehr"}}


@recipe("POST /api/audit/{decision_id}/feedback")
def _feedback(world: World) -> dict[str, Any]:
    body = {
        "rating": "down",
        "reporter": "a-reviewer",
        "note": "A synthetic note.",
        "expected": {"question": "request", "label": "other"},
    }
    return {"path": {"decision_id": world.decision("automated")["id"]}, "json": body}


@recipe("POST /api/audit/{decision_id}/erase")
def _erase(world: World) -> dict[str, Any]:
    return {"path": {"decision_id": world.decision("shadow")["id"]}, "json": {"reason": "request"}}


@recipe("POST /api/agents/{namespace}/{name}/actions")
def _action(world: World) -> dict[str, Any]:
    """An action with an effect, asked for after a decision that awaits its review."""
    made = world.decision("pending")
    body = {
        "decision_id": made["id"],
        "name": "send_template",
        "arguments": {"template": "received"},
    }
    return {"path": named(WRITER), "json": body}


def _released_contact(world: World) -> tuple[str, dict[str, Any]]:
    """A fresh automated decision's contact, released with it and checked online: its
    decision's id and the action as the answer gave it, its release token with it."""
    made = world.decision("automated")
    (contact,) = [a for a in made["actions"] if a.get("check") == "online"]
    assert contact["disposition"] == "released" and contact["release"], contact
    return str(made["id"]), contact


@recipe("POST /api/actions/{action_id}/start")
def _start(world: World) -> dict[str, Any]:
    """Starting it with its token, as the caller the token is for: who decided."""
    _, contact = _released_contact(world)
    return {
        "path": {"action_id": contact["id"]},
        "json": {"token": contact["release"]},
        "headers": world.caller("reviewer"),
    }


@recipe("POST /api/actions/{action_id}/receipt")
def _receipt(world: World) -> dict[str, Any]:
    """Its runner's receipt, once it started it."""
    decision_id, contact = _released_contact(world)
    url = f"/api/actions/{contact['id']}/start"
    begun = world.ask("reviewer", "POST", url, json={"token": contact["release"]})
    body = {"decision_id": decision_id, "start_id": begun["start_id"], "outcome": "done"}
    return {
        "path": {"action_id": contact["id"]},
        "json": body,
        "headers": world.caller("reviewer"),
    }


@recipe("POST /api/agents/{namespace}/{name}/evals")
def _evals(world: World) -> dict[str, Any]:
    return {"json": {"dataset": "test", "limit": 2, "providers": {"router": "rules"}}}


@recipe("GET /api/monitoring")
def _monitoring(world: World) -> dict[str, Any]:
    return {"query": {"agent_id": AGENT}}


@recipe("GET /api/deployments")
def _deployments(world: World) -> dict[str, Any]:
    """The deployment's records are its operator's: an administrator of the organization that
    operates it, beyond the route's permission."""
    return {"headers": world.caller("admin")}


# -- keys, holds, approvals, connections, the checkpoint ----------------------------------------


@recipe("POST /api/auth/keys")
def _key(world: World) -> dict[str, Any]:
    return {"json": {"name": "a key", "role": "viewer", "scope": "system/Task.rs", "days": 30}}


@recipe(
    "GET /api/auth/keys/{key_id}/history",
    "POST /api/auth/keys/{key_id}/rotate",
    "DELETE /api/auth/keys/{key_id}",
)
def _a_key(world: World) -> dict[str, Any]:
    return {"path": {"key_id": world.key()}}


@recipe("POST /api/holds")
def _hold(world: World) -> dict[str, Any]:
    return {"json": {"agent_id": AGENT, "agent_digest": None, "reason": "a synthetic drill"}}


@recipe("DELETE /api/holds/{hold_id}")
def _lift(world: World) -> dict[str, Any]:
    return {"path": {"hold_id": world.hold()}}


@recipe("POST /api/governance")
def _approve(world: World) -> dict[str, Any]:
    body = {
        "agent_id": CLINICAL,
        "reference": "a synthetic minute",
        "days": 30,
        "approver": "a-chair",
    }
    return {"json": body}


@recipe("DELETE /api/governance/{approval_id}")
def _revoke(world: World) -> dict[str, Any]:
    return {"path": {"approval_id": world.approval()}}


def in_force(world: World) -> dict[str, Any] | None:
    """The approval in force for the pulled agent's digest, if any."""
    found = world.ask("viewer", "GET", "/api/registry-approvals", params={"agent_id": PULLED})
    active: dict[str, Any] | None = found["active"]
    return active


@recipe("POST /api/registry-approvals")
def _approve_pulled(world: World) -> dict[str, Any]:
    """The pulled agent's digest approved: an approval in force for it is revoked first."""
    active = in_force(world)
    if active is not None:
        world.ask("governance", "DELETE", f"/api/registry-approvals/{active['id']}")
    body = {
        "agent_id": PULLED,
        "agent_digest": world.pulled.digest,
        "reference": "a synthetic minute",
    }
    return {"json": {**body, "approver": "a-chair"}}


@recipe("DELETE /api/registry-approvals/{approval_id}")
def _revoke_pulled(world: World) -> dict[str, Any]:
    """The approval in force for the pulled agent's digest, made here if none is."""
    active = in_force(world)
    if active is not None:
        return {"path": {"approval_id": active["id"]}}
    route, digest = "/api/registry-approvals", world.pulled.digest
    return {"path": {"approval_id": world.approval(route, agent_id=PULLED, agent_digest=digest)}}


def service(world: World) -> dict[str, Any]:
    """Where the bundled agent's service answers, with a token where one can be kept sealed."""
    token = {"token": "a-synthetic-token"} if world.signed_in else {}
    return {"endpoint": "https://agent.example.test/decide", **token, "allow_origin": False}


@recipe("PUT /api/connections/{namespace}/{name}")
def _connect(world: World) -> dict[str, Any]:
    return {"path": named(DEMO), "json": service(world)}


@recipe(
    "GET /api/connections/{namespace}/{name}",
    "POST /api/connections/{namespace}/{name}/check",
    "DELETE /api/connections/{namespace}/{name}",
)
def _connected(world: World) -> dict[str, Any]:
    """The bundled agent, with a connection set for it."""
    world.ask("admin", "PUT", f"/api/connections/{DEMO[0]}/{DEMO[1]}", json=service(world))
    return {"path": named(DEMO)}


@recipe("GET /api/audit/checkpoint")
def _checkpoint(world: World) -> dict[str, Any]:
    """The day's checkpoint, signed by the scheduled job first."""

    def signed() -> None:
        world.decision("automated")
        cron = {"authorization": f"Bearer {CRON}"}
        world.ask(cron, "GET", "/api/internal/checkpoint")

    world.once("checkpoint", signed)
    return {}


# -- FHIR, CDS Hooks, an EHR's launch -----------------------------------------------------------


@recipe("GET /fhir/Task/{resource_id}")
def _task(world: World) -> dict[str, Any]:
    return {"path": {"resource_id": world.decision("pending")["id"]}}


@recipe("GET /fhir/Task/{resource_id}/_history/{version_id}")
def _task_version(world: World) -> dict[str, Any]:
    return {"path": {"resource_id": world.decision("pending")["id"], "version_id": "1"}}


def a_resource(kind: str) -> Recipe:
    return lambda world: {"path": {"resource_id": world.first(f"/fhir/{kind}")}}


for _kind in ("AuditEvent", "Provenance", "CodeSystem"):
    RECIPES[f"GET /fhir/{_kind}/{{resource_id}}"] = a_resource(_kind)
RECIPES["GET /fhir/OperationDefinition/{resource_id}"] = lambda world: {
    "path": {"resource_id": "decide"}
}
RECIPES["GET /fhir/NamingSystem/{resource_id}"] = lambda world: {
    "path": {"resource_id": "decision-id"}
}
for _kind in ("Task", "AuditEvent", "Provenance", "CodeSystem"):
    RECIPES[f"POST /fhir/{_kind}/_search"] = lambda world: {"json": {"_count": "1"}}


@recipe("POST /api/agents/{namespace}/{name}/fhir/decide")
def _fhir_decide(world: World) -> dict[str, Any]:
    return {"json": us_core_triage()}


@recipe("POST /fhir/$decide")
def _decide_operation(world: World) -> dict[str, Any]:
    parameters = [
        {"name": "agent", "valueString": AGENT},
        {"name": "data", "resource": us_core_triage()},
    ]
    return {"json": {"resourceType": "Parameters", "parameter": parameters}}


@recipe("POST /cds-services/{service_id}")
def _hook(world: World) -> dict[str, Any]:
    return {"path": {"service_id": cds_messages.SERVICE}, "json": cds_messages.message_hook()}


@recipe("POST /cds-services/{service_id}/feedback")
def _card_feedback(world: World) -> dict[str, Any]:
    """What a clinician did with a card the hook answered: accepted, its suggestion taken."""
    hook = f"/cds-services/{cds_messages.SERVICE}"
    cards = world.ask("reviewer", "POST", hook, json=cds_messages.message_hook())["cards"]
    return {
        "path": {"service_id": cds_messages.SERVICE},
        "json": feedback(accepted(cards[0]["uuid"])),
    }


@recipe("GET /api/smart/patient")
def _patient(world: World) -> dict[str, Any]:
    return {"headers": world.launch()}


@recipe("GET /api/smart/focus")
def _focus(world: World) -> dict[str, Any]:
    return {"headers": world.launch(), "query": {"agent_id": CHART}}


@recipe("POST /api/smart/decide")
def _launch_decide(world: World) -> dict[str, Any]:
    body = {"agent_id": CHART, "focus": f"Patient/{PATIENT}"}
    return {"headers": world.launch(), "json": body}


@recipe("POST /api/system/ehr-check")
def _ehr_check(world: World) -> dict[str, Any]:
    return {"json": {"base": ISS}}


# -- people, with memberships -------------------------------------------------------------------


@recipe("POST /api/auth/organization")
def _choose(world: World) -> dict[str, Any]:
    return {"json": {"org": ORG}}


@recipe("POST /api/auth/access-requests")
def _ask_to_join(world: World) -> dict[str, Any]:
    """A person of no organization asks to join the world's."""
    email = f"asker-{next(world.fresh)}@example.org"
    return {"headers": world.stranger(email), "json": {"org": ORG}}


@recipe("POST /api/auth/access-requests/{request_id}")
def _handle(world: World) -> dict[str, Any]:
    body = {"outcome": "granted", "roles": ["viewer"]}
    return {"path": {"request_id": world.access_request()}, "json": body}


@recipe("POST /api/auth/invitations")
def _invite(world: World) -> dict[str, Any]:
    email = f"invited-{next(world.fresh)}@example.org"
    return {"json": {"email": email, "roles": ["viewer"], "days": 7}}


@recipe("DELETE /api/auth/invitations/{invitation_id}")
def _withdraw_invitation(world: World) -> dict[str, Any]:
    return {"path": {"invitation_id": world.invitation()["id"]}}


@recipe("POST /api/auth/invitations/accept")
def _accept(world: World) -> dict[str, Any]:
    """The person an invitation is for accepts it, signed in with its address, verified."""
    made = world.invitation()
    token = str(made["link"]).removeprefix("/invite#")
    return {"headers": world.stranger(made["email"]), "json": {"token": token}}


@recipe("PUT /api/auth/members/{membership_id}/roles")
def _roles(world: World) -> dict[str, Any]:
    return {"path": {"membership_id": world.membership()}, "json": {"roles": ["reviewer"]}}


@recipe("DELETE /api/auth/members/{membership_id}")
def _remove(world: World) -> dict[str, Any]:
    return {"path": {"membership_id": world.membership()}}


@recipe("POST /api/written/labelling/{assignment_id}")
def _grade(world: World) -> dict[str, Any]:
    return {"path": {"assignment_id": world.assignment()}, "json": {"labels": PASS}}


# -- the registry: its people, its reviewers ----------------------------------------------------


@recipe("POST /api/registry/namespaces")
def _claim(world: World) -> dict[str, Any]:
    body = {"name": f"space-{next(world.fresh)}", "display_name": "A publisher (synthetic)"}
    return {"headers": world.outsider(), "json": body}


@recipe("POST /api/registry/namespaces/{namespace}/keys")
def _publisher_key(world: World) -> dict[str, Any]:
    _, public = archive.generate_key()
    boss = world.publisher().boss
    return {"headers": boss, "path": PUBLISHED, "json": {"public_pem": public.decode()}}


@recipe("POST /api/registry/tokens")
def _mint(world: World) -> dict[str, Any]:
    body = {"namespace": PUBLISHED["namespace"], "name": "ci", "days": 30}
    return {"headers": world.publisher().boss, "json": body}


@recipe("DELETE /api/registry/tokens/{token_id}")
def _revoke_token(world: World) -> dict[str, Any]:
    boss = world.publisher().boss
    token = {"namespace": PUBLISHED["namespace"], "name": "to revoke"}
    made = world.ask(boss, "POST", "/api/registry/tokens", json=token)
    return {"headers": boss, "path": {"token_id": made["id"]}}


@recipe("POST /api/registry/sites")
def _register_site(world: World) -> dict[str, Any]:
    return {"headers": world.outsider(), "json": {"name": "A site (synthetic)"}}


@recipe("POST /api/registry/sites/{site_id}/keys")
def _site_key(world: World) -> dict[str, Any]:
    site = world.site(keyed=False, verified=False)
    body = {"public_pem": site.key["public_pem"], "proof": site.key["proof"]}
    return {"headers": site.owner, "path": {"site_id": site.id}, "json": body}


@recipe("DELETE /api/registry/sites/{site_id}/keys/{key_id}")
def _revoke_site_key(world: World) -> dict[str, Any]:
    site = world.site(verified=False)
    path = {"site_id": site.id, "key_id": site.key["key_id"]}
    body = {"reason": "laptop lost", "compromised": True}
    return {"headers": site.owner, "path": path, "json": body}


@recipe("POST /api/registry/review/sites/{site_id}")
def _verify_site(world: World) -> dict[str, Any]:
    site = world.site(verified=False)
    body = {"decision": "approve", "note": "called their CMIO"}
    return {"path": {"site_id": site.id}, "json": body}


@recipe("POST /api/registry/review/namespaces/{namespace}")
def _decide_claim(world: World) -> dict[str, Any]:
    """Another organization's pending claim, with its first publish, approved."""
    name = f"space-{next(world.fresh)}"
    claimed = load_agent(small_copy(world.tmp_path / "claims", f"{name}/inbox"))
    world.claimant(world.outsider(), claimed)
    return {"path": {"namespace": name}, "json": {"decision": "approve", "note": "read"}}


@recipe("POST /api/registry/review/namespaces/{namespace}/publisher-type")
def _publisher_type(world: World) -> dict[str, Any]:
    world.publisher()
    return {"path": PUBLISHED, "json": {"publisher_type": "verified"}}


def the_published(world: World) -> dict[str, Any]:
    """The publisher's agent as the registry holds it."""
    world.publisher()
    return {"path": {**PUBLISHED, "version": world.pulled.version}}


def a_spare(world: World) -> dict[str, str]:
    spare = world.spare()
    return {**PUBLISHED, "name": spare.id.split("/")[1], "version": spare.version}


RECIPES["GET /api/registry/review/agents/{namespace}/{name}/{version}"] = the_published


@recipe("POST /api/registry/review/agents/{namespace}/{name}/{version}")
def _review_version(world: World) -> dict[str, Any]:
    return {**the_published(world), "json": {"risk_level": 1, "note": "read"}}


@recipe("POST /api/registry/review/agents/{namespace}/{name}/{version}/recall")
def _recall(world: World) -> dict[str, Any]:
    return {"path": a_spare(world), "json": {"reason": "a fault", "severity": "high"}}


@recipe("POST /api/registry/review/agents/{namespace}/{name}/{version}/delete")
def _delete_version(world: World) -> dict[str, Any]:
    return {"path": a_spare(world), "json": {"reason": "carried what it should not"}}


# -- the registry's own routes ------------------------------------------------------------------


def _registry_head(world: World) -> Any:
    """Sign after the first publication and any recall the previous operation made."""
    world.publisher()
    writer = world.app.state.registry_log.integrator()
    while writer.turn().more:
        pass
    answer = world.ask({}, "GET", "/registry/v1/log/head")
    return log_format.read_head(log_format.read_note(answer["note"]).text, "registry")


@recipe("GET /registry/v1/log/head", "GET /registry/v1/log/keys", "GET /registry/v1/log/root")
def _registry_notes(world: World) -> dict[str, Any]:
    _registry_head(world)
    return {}


@recipe("GET /registry/v1/log/receipts")
def _registry_receipt(world: World) -> dict[str, Any]:
    head = _registry_head(world)
    return {
        "query": {
            "version": f"{PULLED}@{world.pulled.version}",
            "size": head.size,
            "time": head.time,
        }
    }


@recipe("GET /registry/v1/log/recalls")
def _registry_recalls(world: World) -> dict[str, Any]:
    return {"query": {"size": _registry_head(world).size}}


@recipe("GET /registry/v1/log/proof/consistency")
def _registry_proof(world: World) -> dict[str, Any]:
    return {"query": {"from": 1, "to": _registry_head(world).size}}


@recipe("GET /registry/v1/log/entries/{index}")
def _registry_entry(world: World) -> dict[str, Any]:
    _registry_head(world)
    return {"path": {"index": 0}}


@recipe("GET /registry/v1/log/stream")
def _registry_stream(world: World) -> dict[str, Any]:
    _registry_head(world)
    return {"headers": world.publisher().bearer}


@recipe("GET /registry/v1/log/tile/{path}")
def _registry_tile(world: World) -> dict[str, Any]:
    size = _registry_head(world).size
    return {"path": {"path": log_format.tile_path(0, 0, min(256, size)).removeprefix("tile/")}}


for _path in (
    "namespaces/{namespace}",
    "agents/{namespace}/{name}",
    "agents/{namespace}/{name}/{version}",
    "agents/{namespace}/{name}/{version}/archive",
    "agents/{namespace}/{name}/{version}/evaluations",
    "agents/{namespace}/{name}/badge.svg",
    "agents/{namespace}/{name}/evaluation",
    "agents/{namespace}/{name}/site-evidence",
    "agents/{namespace}/{name}/tickets",
    "agents/{namespace}/{name}/reports",
):
    RECIPES[f"GET /registry/v1/{_path}"] = the_published
RECIPES["GET /registry/v1/registry-key"] = lambda world: {}


@recipe("PUT /registry/v1/agents/{namespace}/{name}/{version}")
def _publish(world: World) -> dict[str, Any]:
    publisher, agent = world.publisher(), world.unpublished()
    path = {**PUBLISHED, "name": agent.id.split("/")[1], "version": agent.version}
    content = archive.build(agent, publisher.key)
    return {"headers": publisher.bearer, "path": path, "content": content}


@recipe("POST /registry/v1/namespaces/{namespace}/keys")
def _registry_key(world: World) -> dict[str, Any]:
    _, public = archive.generate_key()
    bearer = world.publisher().bearer
    return {"headers": bearer, "path": PUBLISHED, "json": {"public_pem": public.decode()}}


@recipe("POST /registry/v1/agents/{namespace}/{name}/{version}/yank")
def _yank(world: World) -> dict[str, Any]:
    """A version yanked by its publisher: the record, signed by the namespace's key."""
    publisher, path = world.publisher(), a_spare(world)
    agent = f"{path['namespace']}/{path['name']}"
    held = world.ask({}, "GET", f"/registry/v1/agents/{agent}/{path['version']}")
    record = yank.sign(
        agent=agent,
        version=path["version"],
        digest=held["digest"],
        archive_sha256=held["archive_sha256"],
        reason="routes chest pain as routine",
        severity="high",
        signer="publisher",
        key=publisher.key,
        key_id=archive.key_id(publisher.key.public_key()),
    )
    return {"headers": publisher.bearer, "path": path, "json": {"record": record}}


@recipe("POST /registry/v1/agents/{namespace}/{name}/{version}/evaluations")
def _evaluate(world: World) -> dict[str, Any]:
    bearer = world.publisher().bearer
    return {**the_published(world), "headers": bearer, "json": world.signed_evaluation()}


@recipe("GET /registry/v1/agents/{namespace}/{name}/{version}/evaluations/{evaluation_id}")
def _evaluation(world: World) -> dict[str, Any]:
    path = {**PUBLISHED, "version": world.pulled.version, "evaluation_id": world.evaluation()}
    return {"path": path}


@recipe("POST /registry/v1/tickets")
def _ticket(world: World) -> dict[str, Any]:
    return {"json": world.ticket_request()}


@recipe("POST /registry/v1/tickets/{ticket_id}/withdraw")
def _withdraw_ticket(world: World) -> dict[str, Any]:
    ticket = world.ticket()["ticket"]["id"]
    record = world.verified_site().signs.sign(site_signing.TICKET_WITHDRAWAL, {"ticket": ticket})
    return {"path": {"ticket_id": ticket}, "json": {"record": record}}


@recipe("POST /registry/v1/agents/{namespace}/{name}/{version}/reports")
def _share(world: World) -> dict[str, Any]:
    return {**the_published(world), **world.submission()}


@recipe("GET /registry/v1/agents/{namespace}/{name}/reports/{report_id}")
def _report(world: World) -> dict[str, Any]:
    return {"path": {**PUBLISHED, "report_id": world.site_report()}}


@recipe("GET /registry/v1/sites/{site_id}")
def _site(world: World) -> dict[str, Any]:
    return {"path": {"site_id": world.verified_site().id}}


# -- the agent store ----------------------------------------------------------------------------


@recipe("POST /api/store/keys")
def _author_key(world: World) -> dict[str, Any]:
    _, public = archive.generate_key()
    return {"json": {"public_pem": public.decode()}}


@recipe("DELETE /api/store/keys/{key_id}")
def _revoke_author_key(world: World) -> dict[str, Any]:
    _, public = archive.generate_key()
    made = world.ask("admin", "POST", "/api/store/keys", json={"public_pem": public.decode()})
    return {"path": {"key_id": made["key_id"]}}


@recipe("POST /api/store/versions")
def _store_version(world: World) -> dict[str, Any]:
    return {"content": world.signed_archive()}


@recipe("POST /api/store/uploads")
def _begin_upload(world: World) -> dict[str, Any]:
    data = world.signed_archive()
    return {"json": {"size": len(data), "sha256": hashlib.sha256(data).hexdigest()}}


@recipe("PUT /api/store/uploads/{upload_id}/parts/{n}")
def _upload_part(world: World) -> dict[str, Any]:
    author, upload, data = world.upload()
    return {"headers": author, "path": {"upload_id": upload, "n": 0}, "content": data}


@recipe("POST /api/store/uploads/{upload_id}/complete")
def _finish_upload(world: World) -> dict[str, Any]:
    author, upload, data = world.upload()
    world.ask(author, "PUT", f"/api/store/uploads/{upload}/parts/0", content=data)
    return {"headers": author, "path": {"upload_id": upload}}


@recipe("POST /api/store/copies")
def _copy(world: World) -> dict[str, Any]:
    return {"json": {"agent": "/".join(SMALL), "name": f"copy-{next(world.fresh)}"}}


@recipe("GET /api/store/agents/{namespace}/{name}")
def _stored_agent(world: World) -> dict[str, Any]:
    return {"path": {"namespace": ORG, "name": world.a_draft()[0]}}


@recipe("GET /api/store/versions/{digest}", "POST /api/store/versions/{digest}/tests")
def _stored_version(world: World) -> dict[str, Any]:
    return {"path": {"digest": world.a_draft()[1]}}


@recipe("GET /api/store/versions/{digest}/file")
def _stored_file(world: World) -> dict[str, Any]:
    return {"path": {"digest": world.a_draft()[1]}, "query": {"path": "agent.yaml"}}


@recipe("DELETE /api/store/versions/{digest}")
def _delete_draft(world: World) -> dict[str, Any]:
    return {"path": {"digest": world.draft()[1]}}


@recipe("POST /api/store/versions/{digest}/edits")
def _edit(world: World) -> dict[str, Any]:
    """A draft's screen rules edited: a new draft."""
    rules = (TRIAGE_DIR / SCREEN_RULES).read_text(encoding="utf-8")
    edited = rules.replace("default_score: 2.0", f"default_score: {next(world.fresh)}.5")
    assert edited != rules
    body = {"files": [{"path": SCREEN_RULES, "content": edited}]}
    return {"path": {"digest": world.a_draft()[1]}, "json": body}


@recipe("POST /api/store/datasets")
def _dataset(world: World) -> dict[str, Any]:
    body = {"name": f"sample-{next(world.fresh)}", "version": world.a_draft()[1]}
    return {"json": {**body, "content": "\n".join(CASES[:8]) + "\n"}}


@recipe("GET /api/store/datasets/{dataset_id}")
def _a_dataset(world: World) -> dict[str, Any]:
    digest = world.a_draft()[1]
    found = world.once("dataset", lambda: world.dataset(digest))
    return {"path": {"dataset_id": found}}


@recipe("POST /api/store/jobs")
def _job(world: World) -> dict[str, Any]:
    digest = world.a_draft()[1]
    return {"json": {"version": digest, "dataset": {"id": world.dataset(digest)}}}


@recipe("GET /api/store/jobs/{job_id}")
def _a_job(world: World) -> dict[str, Any]:
    return {"path": {"job_id": world.compared()["draft"]}}


@recipe("POST /api/store/jobs/{job_id}/advance")
def _advance(world: World) -> dict[str, Any]:
    digest = world.a_draft()[1]
    job = world.job(version=digest, dataset={"id": world.dataset(digest)})
    return {"path": {"job_id": job["id"]}}


@recipe("GET /api/store/comparisons")
def _compare(world: World) -> dict[str, Any]:
    return {"query": world.compared()}


@recipe("POST /api/store/agents/{namespace}/{name}/improvement")
def _improve(world: World) -> dict[str, Any]:
    """Building a dataset from reviewers' corrections reads patients' inputs: the author is
    one who may read them."""
    name, digest = world.corrected()
    path = {"namespace": ORG, "name": name}
    return {"headers": world.reader(), "path": path, "json": {"version": digest}}


@recipe("GET /api/store/versions/{digest}/proposed-tests")
def _proposed(world: World) -> dict[str, Any]:
    digest, dataset = world.improvement()
    return {"headers": world.reader(), "path": {"digest": digest}, "query": {"dataset": dataset}}


@recipe("POST /api/store/versions/{digest}/proposed-tests/{dataset_id}/{case_id}")
def _accept_proposal(world: World) -> dict[str, Any]:
    digest, dataset = world.improvement()
    url = f"/api/store/versions/{digest}/proposed-tests"
    shown = world.ask(world.reader(), "GET", url, params={"dataset": dataset})
    path = {"digest": digest, "dataset_id": dataset, "case_id": shown["cases"][0]["case"]}
    return {"headers": world.reader(), "path": path, "json": {"accept": True}}


@recipe("POST /api/store/promotions")
def _promote(world: World) -> dict[str, Any]:
    digest, report = world.reported()
    body = {"version": digest, "reports": [report], "reference": "CAB-2026-11"}
    return {"json": {**body, "note": "A synthetic note.", "automate": False}}


@recipe("POST /api/store/promotions/{promotion_id}/retire")
def _retire(world: World) -> dict[str, Any]:
    return {"path": {"promotion_id": world.promotion()}}
