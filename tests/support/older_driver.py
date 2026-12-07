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

The steps use only the public Python API that 0.1.2, 0.2.0, 0.2.1, 0.2.2, 0.3.0 and 0.3.1 all
have (`mendari.AuditStore`, `mendari.Decision`):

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

Standard output carries nothing but these lines: whatever the release prints goes to standard
error."""

from __future__ import annotations

import inspect
import json
import os
import signal
import sys
import traceback
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

DEMO_AGENT = "mendari/portal-message-agent"
DEFAULT_TIMEOUT = 60.0


class Driver:
    def __init__(self) -> None:
        self.store: Any = None
        self.decision: Any = None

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

    def close(self) -> None:
        if self.store is not None:
            self.store.close()
            self.store = self.decision = None

    def _store(self) -> Any:
        if self.store is None:
            raise RuntimeError("no store is open: send `open` first")
        return self.store

    def _decision(self) -> Any:
        self._store()
        return self.decision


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
