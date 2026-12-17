# SPDX-License-Identifier: Apache-2.0
"""A real engine for a test that stands outside it: `mendari serve` in a process of its own, with
sign-in on (no identity provider is asked: the callers hold machine keys and session rows), two
organizations' credentials, and the log's key, stopped and started again as its operator does.

Every agent, message, person and key is synthetic."""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from mendari.server import scopes
from tests.conftest import ROOT, encrypt_mode, encrypted_store, message, signed_in
from tests.support.log_http import ACTIONS, minis, signing
from tests.test_stop import free_port

ORGS = ("north", "south")
HOST = "127.0.0.1"


class Served:
    """The engine's process on `target`, its address, and its callers' request headers."""

    def __init__(
        self,
        target: str,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        prepare: Callable[[str | Path], None],
    ):
        self.target, self._said = target, tmp_path / "serve.log"
        self._process: subprocess.Popen[bytes] | None = None
        self.base = ""
        signing(monkeypatch)
        encrypt_mode(monkeypatch)
        for name, value in {
            "MENDARI_OIDC_ISSUER": "https://idp.example.org",
            "MENDARI_OIDC_CLIENT_ID": "mendari-outside",
            "MENDARI_LOG_BATCH_MS": "50",
            "MENDARI_DRAIN_S": "0",
            "MENDARI_AGENTS_PATH": str(minis(tmp_path)[0]),
            "PYTHONPATH": str(ROOT / "src"),
        }.items():
            monkeypatch.setenv(name, value)
        self.keys: dict[str, str] = {}
        self.headers: dict[str, dict[str, str]] = {}
        prepare(target)  # once the settings name the log: a store made before them opens another
        with encrypted_store(target) as store:
            for org in ORGS:
                for name, role, scope in (
                    ("service", "service", None),
                    ("reader", "viewer", None),
                    ("decides", "service", scopes.DECIDE),
                    ("fhir", "viewer", "system/*.rs"),
                ):
                    made = store.create_api_key(
                        org=org, name=name, role=role, scopes=scope, created_by="t"
                    )
                    self.keys[f"{name}:{org}"] = made["key"]
                    bearer = {"Authorization": f"Bearer {made['key']}"}
                    self.headers[f"{name}:{org}"] = bearer
                for role in ("reviewer", "admin"):
                    self.headers[f"{role}:{org}"] = signed_in(store, role=role, org=org, host=HOST)

    def start(self) -> None:
        port = free_port()
        self.base = f"http://{HOST}:{port}"
        with self._said.open("ab") as said:
            self._process = subprocess.Popen(
                [sys.executable, "-m", "mendari.cli", "serve", "--port", str(port), "--db",
                 self.target],
                env=dict(os.environ), stdout=said, stderr=said,
            )  # fmt: skip
        until = time.monotonic() + 120
        while True:
            assert self._process.poll() is None, self._said.read_text()
            try:
                if httpx.get(f"{self.base}/api/health/live").status_code == 200:
                    return
            except httpx.HTTPError:
                pass
            assert time.monotonic() < until, "the server did not start"
            time.sleep(0.05)

    def stop(self) -> None:
        if self._process is not None:
            self._process.send_signal(signal.SIGTERM)
            self._process.wait(60)
            self._process = None

    def close(self) -> None:
        if self._process is not None:
            self._process.kill()
            self._process.wait(60)

    def get(self, path: str, who: str | None) -> httpx.Response:
        headers = {} if who is None else self.headers[who]
        return httpx.get(f"{self.base}{path}", headers=headers, timeout=30)

    def decide(self, org: str, text: str, who: str = "service") -> dict[str, Any]:
        """A decision whose events a signed head covers: its answer, with its full receipt."""
        answered = httpx.post(
            f"{self.base}/api/agents/{ACTIONS}/decide",
            json=message(text),
            headers=self.headers[f"{who}:{org}"],
            timeout=30,
        )
        assert answered.status_code == 200, answered.text
        made: dict[str, Any] = answered.json()
        until = time.monotonic() + 60
        path = f"/api/log/receipts/{made['id']}"
        while (asked := self.get(path, f"reader:{org}")).status_code == 202:
            assert time.monotonic() < until, "no head covered the decision"
            time.sleep(0.02)
        assert asked.status_code == 200, asked.text
        return made

    def size(self) -> int:
        """The size its newest head says, once every chained event is under it."""
        until = time.monotonic() + 60
        while True:
            lag = self.get("/api/health", "reader:north").json()["log"]["behind"]
            head = self.get("/api/log/head", "reader:north")
            if not lag and head.status_code == 200:
                return int(head.json()["note"].split("\n")[1])
            assert time.monotonic() < until, "the log stayed behind: " + self._said.read_text()
            time.sleep(0.02)

    def command(self, *args: str, **settings: str) -> str:
        """One of the operator's commands, on the same database and settings."""
        ran = subprocess.run(
            [sys.executable, "-m", "mendari.cli", *args, "--db", self.target],
            env={**os.environ, **settings},
            capture_output=True, text=True, timeout=120, check=False,
        )  # fmt: skip
        assert ran.returncode == 0, ran.stdout + ran.stderr
        return ran.stdout
