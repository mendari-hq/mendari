# SPDX-License-Identifier: Apache-2.0
"""One offline observation, run by filename with python -I in an empty directory.

Only the driver and its HTTP observer are supplied by the candidate. The tagged
tests, declarations, fixtures and applications all come from the measured tree.
Never write a request, draft, evidence text, secret or answer salt to the result.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import runpy
import socket
import sqlite3
import sys
from contextlib import closing
from copy import deepcopy
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

Document = dict[str, Any]
LIMIT = 1 << 20


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _canonical(value: Any) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def _offline(*args: Any, **kwargs: Any) -> Any:
    raise RuntimeError("contract probe attempted network access")


def _agent() -> Document:
    from mendari import agent_kit as kit
    from mendari.core import spec
    from mendari.errors import ProviderError
    from mendari.providers import agent, upstream

    questions = {
        "route": spec.Question(
            instructions="Select a route.", criteria={"z": "First", "a": "Last"}
        ),
        "rank": spec.Question.model_validate(
            {
                "type": "score",
                "instructions": "Select a level.",
                "levels": {
                    "first": {"score": 0, "criterion": "Low"},
                    "last": {"score": 2, "criterion": "High"},
                },
            }
        ),
    }
    actions = {
        "assign": spec.ActionSpec.model_validate(
            {
                "description": "Choose a queue.",
                "effect": "write",
                "schema": {
                    "type": "object",
                    "properties": {"queue": {"type": "string", "enum": ["z", "a"]}},
                    "required": ["queue"],
                    "additionalProperties": False,
                },
            }
        )
    }
    outputs = {"draft": spec.WrittenOutput(description="Draft.", slot="reader", max_chars=40)}
    data: Document = {}
    for mode in ("minimal", "declared"):
        extra = mode == "declared"
        request = agent.request_body(
            "synthetic/contract",
            "reader",
            questions,
            {},
            service_id="router" if extra else None,
            actions=actions if extra else None,
            outputs=outputs if extra else None,
        )
        case = kit.Case.parse(request)
        response = kit.respond(
            case,
            {"route": {"z": 1, "a": 1}, "rank": ("first", 0.75)},
            service_version="r1" if extra else None,
            actions=[("assign", {"queue": "z"})] if extra else None,
            usage={"input_tokens": 2, "output_tokens": 1} if extra else None,
        )
        validated = agent.validate_response(
            response, questions, actions=extra, outputs=outputs if extra else None
        )
        data[mode] = {
            "request": request,
            "parsed": asdict(case),
            "response": response,
            "validated": validated,
        }
    refusals = {}
    for name in ("incomplete", "probability", "score", "arguments", "missing_label", "usage"):
        bad = deepcopy(data["declared"]["response"])
        if name == "incomplete":
            del bad["answers"]["rank"]
        elif name == "probability":
            bad["answers"]["route"]["probabilities"] = {"z": 1.25, "a": -0.25}
        elif name == "score":
            bad["answers"]["rank"]["value"] = 3
        elif name == "arguments":
            bad["actions"][0]["arguments"] = []
        elif name == "missing_label":
            bad["answers"]["route"]["probabilities"] = {"z": 1.0}
        else:
            bad["usage"]["output_tokens"] = -1
        try:
            agent.validate_response(bad, questions, actions=True, outputs=outputs)
        except ProviderError as exc:
            refusals[name] = exc.code
        else:
            raise ValueError("agent negative control was accepted")
    data["refusals"] = refusals
    with upstream.scoped("synthetic"):
        draws = [upstream.upstream_key("reader"), upstream.upstream_key("reader")]
        with upstream.running(1):
            draws.append(upstream.upstream_key("reader"))
        with upstream.checking():
            draws.append(upstream.upstream_key("reader"))
    if len(set(draws)) != len(draws):
        raise ValueError("independent agent draws share an identity")
    data["draws_sha256"] = _sha(_canonical(draws))
    data["limits"] = {
        "input": kit.MAX_INPUT_CHARS,
        "response": kit.MAX_RESPONSE_BYTES,
        "actions": kit.MAX_ACTIONS,
        "arguments": kit.MAX_ARGUMENT_CHARS,
        "questions": kit.MAX_QUESTIONS,
    }
    data["manifest_version"] = spec.SPEC_VERSION
    data["manifest_sha256"] = _sha(_canonical(spec.AgentManifest.model_json_schema()))
    data["provider_sha256"] = _sha(_canonical(agent.AgentConfig.model_json_schema()))
    return data


def _decisions(target: Path) -> Document:
    from mendari import AuditStore, Decision
    from mendari.core import tenancy
    from mendari.core.phi import PhiPolicy

    refill = {
        "message": {"body": "Please refill my lisinopril, I am running low.", "subject": "Refill"}
    }
    question = {"message": {"body": "Hello, I have a question about my bill from last month."}}
    cases: Document = {}
    with (
        AuditStore(target, phi=PhiPolicy(mode="hash", hash_key=b"h" * 32)) as store,
        closing(sqlite3.connect(target)) as db,
    ):
        if store.phi.mode != "hash":
            raise ValueError("unprotected decision fixture")
        decide = Decision.from_hub("mendari/portal-message-agent", store=store)
        results = {
            "auto": decide(refill),
            "review": decide(question),
            "shadow": decide.decide(refill, shadow=True),
            "refused": decide({}),
        }
        for name, result in results.items():
            raw, status = db.execute(
                "SELECT record, review_status FROM decisions WHERE id=?", (result.id,)
            ).fetchone()
            if len(raw) > 32768:
                raise ValueError("excessive decision fixture")
            record = json.loads(raw)
            events = [
                {"subject": subject, "kind": kind, "payload": json.loads(payload)}
                for subject, kind, payload in db.execute(
                    "SELECT decision_id,event,payload FROM audit_events "
                    "WHERE decision_id=? ORDER BY seq LIMIT 33",
                    (result.id,),
                )
            ]
            if (
                record["input"] is not None
                or any(answer["evidence"] for answer in record["answers"].values())
                or _canonical(record) != raw.encode()
                or not 1 <= len(events) <= 32
                or events[0]["payload"]["record_sha256"] != _sha(raw.encode())
            ):
                raise ValueError("invalid stored decision fixture")
            cases[name] = {"record": record, "review_status": status, "events": events}
        if not store.verify()["ok"]:
            raise ValueError("decision chain does not verify")
        own = results["auto"].id
        if store.replay_decision(own) is None:
            raise ValueError("missing decision for the scope control")
        with tenancy.acting_for("other"):
            other = store.replay_decision(own) is not None
    return {"cases": cases, "cross_org_replay": other, "policy_replay": "unavailable"}


def _publication(target: Path) -> list[Document]:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from mendari import load_agent
    from mendari.hub import archive, yank
    from mendari.hub.registry import RegistryStore
    from tests.conftest import TRIAGE_DIR

    agent = load_agent(TRIAGE_DIR)
    namespace, name = agent.id.split("/")
    signing = Ed25519PrivateKey.from_private_bytes(bytes(range(32)))
    with RegistryStore(target) as store, closing(sqlite3.connect(target)) as db:
        store.create_namespace(namespace, "community", "Synthetic publisher")
        store.add_key(namespace, archive.public_pem(signing.public_key()).decode(), by="operator")
        made = store.publish(namespace, name, agent.version, archive.build(agent, signing))
        recalled = yank.sign(
            agent=agent.id,
            version=agent.version,
            digest=agent.digest,
            archive_sha256=made["archive_sha256"],
            reason="synthetic withdrawal",
            severity="high",
            signer="publisher",
            key=signing,
            key_id=made["key_id"],
        )
        store.recall(namespace, name, agent.version, recalled, by="publisher")
        if not store.verify()["ok"]:
            raise ValueError("registry chain does not verify")
        return [
            {"subject": subject, "kind": kind, "payload": json.loads(payload)}
            for subject, kind, payload in db.execute(
                "SELECT subject,event,payload FROM hub_events WHERE event LIKE 'agent.%' "
                "ORDER BY seq LIMIT 9"
            )
        ]


def _inventories(folder: Path) -> Document:
    from tests.support import released, writer_pin

    data: Document = {}
    for kind, mark in writer_pin.marks().items():
        target = folder / f"{kind}.db"
        pin = writer_pin.pin_path(mark)
        if pin.stat().st_size > 128 * 1024:
            raise ValueError("oversize writer pin")
        raw = pin.read_bytes()
        held = json.loads(raw)
        listed = writer_pin.listed_kinds()[kind]
        catalog = _canonical(released.catalog(str(target)))
        if (
            released.mark_of(str(target), kind) != mark
            or held["mark"] != mark
            or sorted(held["kinds"]) != listed
            or catalog != _canonical(held["schema"])
        ):
            raise ValueError(f"unclassified {kind} inventory or catalog")
        data[kind] = {
            "mark": mark,
            "pin_sha256": _sha(raw),
            "catalog_sha256": _sha(catalog),
            "kinds": held["kinds"],
            "values": held["values"],
        }
        # A compatible field declaration is still a change to the observation.
        # The separate checker requires both its exact text and the new pin digest.
        if held["compatible"]:
            data[kind]["compatible"] = held["compatible"]
    return data


def _run(folder: Path, documents: Document, *, historical: bool) -> Document:
    from mendari.core import clock, ids

    with (
        ids.seeded(700),
        clock.override(
            utc=lambda: datetime(2026, 12, 12, tzinfo=UTC),
            monotonic=lambda: 0.0,
            chain_uses_clock=True,
            process_wide=True,
        ),
    ):
        decisions = _decisions(folder / "engine.db")
        publication = _publication(folder / "registry.db")
        events = _inventories(folder)
        events["publication"] = publication
        result = {"decisions": decisions, "events": events, "agent": _agent()}
        if historical:
            path = Path(__file__).with_name("contract_counterexamples.py")
            result["historical"] = runpy.run_path(str(path))["observe"](folder)
    http = runpy.run_path(str(Path(__file__).with_name("contract_http.py")))["observe"]
    return {**result, "http": http(folder, documents)}


def main() -> None:
    root, mode, version = sys.argv[1:4]
    tree = Path(root).resolve()
    folder = Path.cwd()
    sys.path.insert(0, str(tree))
    if mode == "wheel":
        # Only the tag's development dependencies (pytest, hypothesis, ...) are
        # missing in an installed wheel. Runtime dependencies have precedence.
        sys.path.append(sys.argv[4])
    else:
        sys.path.insert(0, str(tree / "src"))
    logging.disable()
    socket.socket.connect = _offline  # type: ignore[method-assign]
    socket.create_connection = socket.getaddrinfo = _offline
    os.environ.update(
        MENDARI_PHI_MODE="hash",
        MENDARI_INPUT_HASH_KEY=base64.b64encode(b"h" * 32).decode(),
        MENDARI_NOTICE_ACKNOWLEDGEMENT="off",
    )
    import mendari

    origin = Path(mendari.__file__).resolve().parent
    if mendari.__version__ != version or (
        not origin.is_relative_to(Path(sys.prefix).resolve())
        if mode == "wheel"
        else origin != tree / "src" / "mendari"
    ):
        raise ValueError("wrong Mendari import")
    documents: Document = {}
    output = _canonical(_run(folder, documents, historical=mode != "candidate"))
    openapi = _canonical(documents)
    for name, module in tuple(sys.modules.items()):
        if name.startswith(("mendari.", "tests.")) and getattr(module, "__file__", None):
            wanted = origin if name.startswith("mendari.") else tree / "tests"
            if not Path(str(module.__file__)).resolve().is_relative_to(wanted):
                raise ValueError("mixed source imports")
    if len(output) > LIMIT or len(openapi) > 8 * LIMIT:
        raise ValueError("oversize contract observation")
    (folder / "observed.json").write_bytes(output)
    (folder / "openapi.json").write_bytes(openapi)


if __name__ == "__main__":
    main()
