# SPDX-License-Identifier: Apache-2.0
"""One one-machine install with its continuous archive on, for the trials of a recovery: what
breaks it, what is asked of it, and the drill that measures it (`Drill`), whose report and
witness `scripts/check_recovery_report.py` judges. Docker, synthetic people and messages only."""

from __future__ import annotations

import hashlib
import os
import re
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import Any

import httpx
from scripts import check_recovery_report as judge

from mendari import install
from tests.conftest import ROOT
from tests.test_site_e2e import ADA, DEMO
from tests.test_upgrade_rehearsal import Rehearsal, held


def kept_input(found: httpx.Response) -> bool:
    """Whether a decision's answer (`GET /api/audit/{id}`) shows its kept input: under
    `record.input`, filled for a reader where the site keeps inputs (PHI mode `encrypt`)."""
    assert found.status_code == 200, found.text
    return bool((found.json().get("record") or {}).get("input"))


def drilled_release(version: str, tags: tuple[str, ...], commit: str) -> str:
    """What a drill says it ran: the release only where the tree is at that release's tag, and
    otherwise the commit it was built from, after the version it says (`0.5.2+g53635273a1b2`)."""
    return version if f"v{version}" in tags else f"{version}+g{commit[:12]}"


def until(asked: Callable[[], bool], seconds: float, what: str, every: float = 1) -> None:
    ends = time.monotonic() + seconds
    while not asked():
        assert time.monotonic() < ends, f"not within {seconds:g} s: {what}"
        time.sleep(every)


class ArchivedSite(Rehearsal):
    """A `Rehearsal`, with a folder on "another disk" for its archive. Every container of it is
    named `mendari-archiving-*`, listens on 127.0.0.1 alone and has at most 1 GiB."""

    def __init__(self, folder: Path, name: str = ""):
        super().__init__(folder)
        self.project = f"mendari-archiving-{name or os.getpid()}"
        self.environment |= {
            "COMPOSE_PROJECT_NAME": self.project,
            "SITE_SUBNET": "172.31.90.0/24",
            "SITE_PROXY_ADDRESS": "172.31.90.10",
        }
        self.disk = folder / "disk"
        self.disk.mkdir(exist_ok=True)
        self.store = self.disk / "mendari-archive"

    def installed(self, image: str) -> httpx.Client:
        # The template publishes the front on every address of the machine.
        compose = self.folder / "docker-compose.yml"
        told = compose.read_text()
        for port in ("${SITE_HTTPS_PORT", "${SITE_HTTP_PORT"):
            assert f'"{port}' in told
            told = told.replace(f'"{port}', f'"127.0.0.1:{port}')
        compose.write_text(told)
        operator = super().installed(image)
        capped = ("update", "--memory", "512m", "--memory-swap", "512m", f"{self.project}-idp")
        assert self.docker(*capped).returncode == 0
        return operator

    def archive_on(self, *options: str) -> str:
        return self.done("archive", "on", str(self.disk), *options)

    def span(self) -> Path:
        """The unbroken span of the log being written now."""
        return self.store / (self.store / "current").read_text().strip()

    def proved(self) -> int:
        told = self.folder / "backups" / ".archive-proved"
        return int(told.read_text()) if told.exists() else 0

    def archived(self, seconds: float = 60) -> None:
        """Until everything done by now is known to be in the archive."""
        now = int(time.time()) + 1
        until(lambda: self.proved() >= now, seconds, "the archive proved up to date")

    def problem(self) -> str:
        told = self.folder / "backups" / ".archive-problem"
        return told.read_text().strip() if told.exists() else ""

    def lose_database(self) -> None:
        """Its server and its volume, at once, as a disk that dies takes them."""
        for lost in (
            ("rm", "-f", "-v", f"{self.project}-postgres-1"),
            ("volume", "rm", "-f", f"{self.project}_postgres-data"),
        ):
            gone = self.docker(*lost)
            assert gone.returncode == 0, gone.stderr

    def password(self) -> str:
        return install.parse(self.settings())["POSTGRES_PASSWORD"]

    def remove(self) -> None:
        # Started under a profile of its own, which `down` leaves.
        self.docker("rm", "-f", f"{self.project}-archive-1")
        super().remove()

    def opens_with(self, password: str) -> bool:
        """Whether the database takes `password` from another container of its network."""
        asked = self.docker(
            *("run", "--rm", "--memory", "256m", "--network", f"{self.project}_default"),
            *("-e", f"PGPASSWORD={password}", "--entrypoint", "psql", self.postgres_image()),
            *("-XAtq", "-h", "postgres", "-U", "mendari", "-d", "mendari", "-c", "SELECT 1"),
        )
        return asked.returncode == 0

    def postgres_image(self) -> str:
        told = (self.folder / "docker-compose.yml").read_text()
        return next(
            line.split("image:")[1].strip()
            for line in told.splitlines()
            if "image: postgres:" in line
        )

    def recovering(self) -> bool:
        return (self.folder / "backups" / ".recover-pending").exists()

    def operator(self) -> httpx.Client:
        signed_in = self.sign_in(ADA)
        signed_in.post("/api/notice/acknowledge")
        return signed_in

    def in_image(self, script: Path, *arguments: str) -> str:
        """A script of this repository run in the engine's image, on the site's database."""
        ran = self.docker(
            *("compose", "--project-directory", str(self.folder)),
            *("-f", str(self.folder / "docker-compose.yml"), "run", "--rm", "--no-deps", "-T"),
            *("-v", f"{script}:/script.py:ro", "engine", "python", "/script.py", *arguments),
        )
        assert ran.returncode == 0, ran.stderr[-3000:]
        return ran.stdout.strip()


# -- the drill ------------------------------------------------------------------------------------

OFFERED = 12  # decisions a second, so that ten are answered in each
LOAD_S = 320  # the judge asks for five whole minutes before the fault
PROTECTED_S = 40  # before the fault: when keys, inputs, a hold and effects are acted on
PAUSED_S = 15  # `before_acknowledgement`: how long the archiver had been stopped
STALE_S = 200  # `stale_cut`: how long before the fault the time restored to is
BEAT_S = 5
NO_EVIDENCE = "0" * 64  # the judge's form has no word for "there is none"
# Where each stage begins, by the words `mendari-site recover` says, in the order it says them.
SAID = (
    ("== Stopping the engine", "fence"),
    ("== Making the database again", "stage"),
    ("== 1 of 6", "fence"),
    ("== 2 of 6", "stage"),
    ("== 3 of 6", "verify"),
    ("== 4 of 6", "cut_over"),
    ("== 5 of 6", "reopen"),
    ("MENDARI_LOG_ORIGIN=", "hold"),
    ('  "ended_by"', "verify"),
    ("== 6 of 6", "cut_over"),
    ("What was outstanding", "reconcile"),
)
# What the witness keeps of a decision, worked out alike from its answer and from its row.
ROW = (
    "encode(sha256(convert_to(concat_ws('|', id, created_at, agent_digest, outcome, "
    "coalesce(recommendation, '')), 'UTF8')), 'hex')"
)


def answered(decision: dict[str, Any]) -> str:
    said = (
        decision["id"],
        decision["created_at"],
        decision["agent"]["digest"],
        decision["outcome"],
        decision["recommendation"] or "",
    )
    return hashlib.sha256("|".join(said).encode()).hexdigest()


class Load:
    """Decisions offered at a steady rate from outside, each with when it was sent and first
    answered on the witness's clock. An answer that never came is no decision of the witness's."""

    def __init__(self, clock: Callable[[], int], base: str, key: str):
        self.clock, self.base, self.key = clock, base, key
        self.rows: list[list[Any]] = []
        self.offered = self.failed = self.peak = 0
        self._waiting = 0
        self._lock = threading.Lock()
        self._ended = threading.Event()

    def _one(self, web: httpx.Client, n: int) -> None:
        sent = self.clock()
        row = None
        try:
            body = {"message": {"body": f"I would like to book a visit next week. (load {n})"}}
            answer = web.post(f"/api/agents/{DEMO}/decide", json=body)
            if answer.status_code == 200:
                found = answer.json()
                row = [found["id"], sent, self.clock(), answered(found)]
        except httpx.HTTPError:
            pass
        with self._lock:
            self._waiting -= 1
            if row is None:
                self.failed += 1
            else:
                self.rows.append(row)

    def _offer(self) -> None:
        own = {"Authorization": f"Bearer {self.key}"}
        with (
            httpx.Client(base_url=self.base, verify=False, headers=own, timeout=30) as web,
            ThreadPoolExecutor(32) as pool,
        ):
            begun = time.monotonic()
            # One less than the rate allows by any moment, however the last second is cut.
            due = begun + 1 / OFFERED
            while not self._ended.wait(max(due - time.monotonic(), 0)):
                due += 1 / OFFERED
                with self._lock:
                    self._waiting += 1
                    self.peak = max(self.peak, self._waiting)
                self.offered += 1
                pool.submit(self._one, web, self.offered)

    @contextmanager
    def running(self) -> Iterator[None]:
        offering = threading.Thread(target=self._offer)
        offering.start()
        try:
            yield
        finally:
            self._ended.set()
            offering.join()

    def stop(self) -> None:
        self._ended.set()

    def latency(self, share: float) -> int:
        took = sorted(at - sent for _, sent, at, _ in self.rows)
        return took[min(int(len(took) * share), len(took) - 1)] if took else 0


class Drill:
    """Trials of one install, on one monotonic clock outside it. What each did to the install is
    real; the one who answers for it (and types `recover`) is this controller, which `manual_steps`
    counts as the person it stands in for."""

    def __init__(self, site: ArchivedSite, log: Path):
        self.site, self.log = site, log
        self._began = time.monotonic()
        self.trials: list[dict[str, Any]] = []
        self.witness: list[dict[str, Any]] = []

    def clock(self) -> int:
        return int((time.monotonic() - self._began) * 1000)

    def note(self, words: str) -> None:
        with self.log.open("a") as log:
            log.write(f"{self.clock():>9} {words}\n")

    def _beat(self, beats: list[int]) -> None:
        n, at = len(beats), self.clock()
        kept = self.site.psql(f"INSERT INTO drill.beats VALUES ({n})")
        if kept.returncode == 0:
            beats.append(at)

    def _prepare(self, operator: httpx.Client, runner: httpx.Client) -> dict[str, Any]:
        """What the protections act on, made before the load: so that a cut between the two has
        what they changed, and the protections, not their objects, are what it can lose."""
        keys = []
        for n in range(2):
            made = operator.post("/api/auth/keys", json={"name": f"left-{n}", "role": "service"})
            assert made.status_code == 201, made.text
            keys.append(made.json())
        inputs = [self._decide(runner, "I would like to book a visit. (to erase)") for _ in "ab"]
        return {
            "keys": keys,
            "inputs": [each["id"] for each in inputs],
            "effects": [self._released(operator, runner) for _ in "ab"],
            "unstarted": self._released(operator, runner),
        }

    def _protect(
        self, operator: httpx.Client, runner: httpx.Client, prepared: dict[str, Any]
    ) -> dict[str, list[Any]]:
        """What a recovery must not undo: keys revoked, inputs erased, a hold set, and effects
        started with no receipt."""
        for key in prepared["keys"]:
            assert operator.delete(f"/api/auth/keys/{key['id']}").status_code == 204
        for decision in prepared["inputs"]:
            # The probe's control: the operator is shown the kept input until it is erased.
            assert kept_input(operator.get(f"/api/audit/{decision}")), decision
            asked = operator.post(f"/api/audit/{decision}/erase", json={"reason": "request"})
            assert asked.status_code == 200, asked.text
            assert not kept_input(operator.get(f"/api/audit/{decision}")), decision
        for released in prepared["effects"]:
            begun = self._begin(runner, released)
            assert begun.status_code == 200, begun.text
        answer = operator.post("/api/holds", json={"reason": "the drill's own hold"})
        assert answer.status_code == 201, answer.text
        return {
            "credentials": [key["key"] for key in prepared["keys"]],
            "erasures": prepared["inputs"],
            "holds": [answer.json()["id"]],
            "effects": prepared["effects"],
        }

    def _decide(self, web: httpx.Client, message: str) -> dict[str, Any]:
        answer = web.post(f"/api/agents/{DEMO}/decide", json={"message": {"body": message}})
        assert answer.status_code == 200, answer.text
        found: dict[str, Any] = answer.json()
        return found

    def _released(self, operator: httpx.Client, runner: httpx.Client) -> dict[str, Any]:
        """An action that reaches a patient, released by a reviewer and not started."""
        decision = self._decide(runner, "What are your office hours on Friday?")
        (action,) = [each for each in decision["actions"] if each["check"] == "online"]
        review = {
            "final_label": "other",
            "reviewer": ADA[2],
            "texts": {"acknowledgement": "withhold"},
            "release_actions": [each["id"] for each in decision["actions"]],
        }
        resolved = operator.post(f"/api/review/{decision['id']}", json=review)
        assert resolved.status_code == 200, resolved.text
        return {"decision": decision["id"], "action": action}

    def _ask(self, runner: httpx.Client, released: dict[str, Any]) -> dict[str, Any]:
        action = released["action"]
        asked = {
            "decision_id": released["decision"],
            "name": action["name"],
            "arguments": action["arguments"],
        }
        found: dict[str, Any] = runner.post(f"/api/agents/{DEMO}/actions", json=asked).json()
        return found

    def _begin(self, runner: httpx.Client, released: dict[str, Any]) -> httpx.Response:
        token = self._ask(runner, released).get("release")
        path = f"/api/actions/{released['action']['id']}/start"
        return runner.post(path, json={"token": token} if token else {})

    def _recover(self, marks: list[tuple[int, str]], *options: str) -> None:
        """`mendari-site recover`, each stage's start marked as its words come."""
        with subprocess.Popen(
            ["sh", str(self.site.folder / "mendari-site"), "recover", "--yes", *options],
            env=self.site.environment,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        ) as ran:
            assert ran.stdout is not None
            for line in ran.stdout:
                if not line.startswith(" Container "):
                    self.note(f"recover: {line.rstrip()}")
                for words, stage in SAID:
                    if line.startswith(words):
                        marks.append((self.clock(), stage))
        assert ran.returncode == 0, self.log.read_text()[-4000:]

    def _base_begun(self) -> bool:
        """Whether the base backup asked for is being written: it begins with a checkpoint, which
        the server spreads over minutes unless another is asked for at once."""
        if (self.site.span() / "base" / ".partial" / "base").exists():
            return True
        self.site.sql("CHECKPOINT")
        return False

    def trial(self, kind: str) -> None:
        """One loss of the database and its recovery. The report's figures are worked out here
        from what the trial saw, and again by the judge from the witness."""
        site = self.site
        for hold in held(site):
            site.done("lift", hold["id"])
        operator = site.operator()
        made = operator.post("/api/auth/keys", json={"name": f"runner-{kind}", "role": "service"})
        key = made.json()["key"]
        runner = httpx.Client(
            base_url=site.base,
            verify=False,
            headers={"Authorization": f"Bearer {key}"},
            timeout=60,
        )
        site.clients.append(runner)
        site.sql("CREATE SCHEMA IF NOT EXISTS drill")
        site.sql("DROP TABLE IF EXISTS drill.beats")
        site.sql("CREATE TABLE drill.beats (n integer PRIMARY KEY)")
        site.sql("DROP TABLE IF EXISTS drill.before")
        site.sql("CREATE TABLE drill.before AS SELECT id FROM decisions")
        prepared = self._prepare(operator, runner)
        unstarted = prepared["unstarted"]
        site.archived(180)
        self.note(f"{kind}: begins, {site.sql('SELECT count(*) FROM audit_events')} events")

        beats: list[int] = []
        load = Load(self.clock, site.base, key)
        started = self.clock()
        lasts = LOAD_S if kind != "idle" else 2 * PROTECTED_S
        ends = time.monotonic() + lasts
        protected = None
        stale: tuple[int, str] | None = None
        paused = False
        with load.running() if kind != "idle" else nullcontext():
            while (left := ends - time.monotonic()) > 0:
                self._beat(beats)
                if protected is None and left <= PROTECTED_S:
                    protected = self._protect(operator, runner, prepared)
                if kind == "stale_cut" and stale is None and left <= STALE_S:
                    # The whole second named, on the witness's clock.
                    wall, now = time.time(), self.clock()
                    chosen = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(int(wall)))
                    stale = (now - int((wall - int(wall)) * 1000), chosen)
                if kind == "before_acknowledgement" and not paused and left <= PAUSED_S:
                    assert site.docker("pause", f"{site.project}-archive-1").returncode == 0
                    paused = True
                time.sleep(max(min(BEAT_S, ends - time.monotonic()), 0))
            if kind == "during_upload":
                site.docker("kill", "--signal", "USR1", f"{site.project}-archive-1")
                until(self._base_begun, 120, "a base backup being written", every=0.05)
            load.stop()
            fault = self.clock()
            site.lose_database()
            self.note(f"{kind}: the database and its volume are gone")
        marks: list[tuple[int, str]] = [(fault, "detect")]
        refused = 0
        with httpx.Client(verify=False, timeout=5) as web:
            while refused < 3:
                try:
                    ready = web.get(f"{site.base}/api/health/ready").status_code == 200
                except httpx.HTTPError:
                    ready = False
                refused = 0 if ready else refused + 1
                time.sleep(1)
        marks.append((self.clock(), "stage"))
        self._recover(marks, *(("--to", stale[1]) if stale else ()))
        marks.append((self.clock(), "probe"))

        # Before the probes write any of their own.
        kept = [
            line.split("|")
            for line in site.sql(
                f"SELECT id, {ROW} FROM decisions WHERE id NOT IN (SELECT id FROM drill.before)"
            ).splitlines()
        ]
        own = self._own(protected, unstarted)
        kept = [row for row in kept if row[0] not in own]
        beaten = [int(n) for n in site.sql("SELECT n FROM drill.beats ORDER BY n").splitlines()]
        assert protected is not None
        probes, missed = self._probe(runner, load, {row[0] for row in kept}, protected, unstarted)
        last = max(at for _, _, at in probes)

        stages = dict.fromkeys(judge.STAGES, 0)
        for (at, stage), (then, _) in zip(marks, [*marks[1:], (last, "")], strict=True):
            stages[stage] += then - at
        before = {ident: at for ident, _, at, _ in load.rows if at <= fault}
        restored = {row[0] for row in kept}
        late = [ident for ident, _, at, _ in load.rows if at > fault]
        gone = [at for ident, at in before.items() if ident not in restored]
        reached = beats[beaten[-1]]
        # What the restored database shows it reached: no later than its newest decision sent.
        cut = max([reached, *(sent for i, sent, _, _ in load.rows if i in restored)])
        self.witness.append(
            {
                "kind": kind,
                "load_started_ms": started,
                "fault_ms": fault,
                "acknowledged": load.rows,
                "restored": kept,
                "heartbeats": beats,
                "heartbeats_restored": beaten,
                "probes_ms": [[code, at] for code, _, at in probes],
            }
        )
        self.trials.append(
            {
                "kind": kind,
                "fault": {"code": "database_lost", "injected": True},
                "cut": {"requested_ms": stale[0] if stale else fault, "actual_ms": cut},
                "requests": {
                    "offered": load.offered,
                    "admitted": load.offered,
                    "failed": load.failed,
                    "completed": len(load.rows),
                },
                "latency_ms": {"p50": load.latency(0.5), "p99": load.latency(0.99)},
                "peak_queue": load.peak,
                "measured": {
                    "acknowledged": len(before),
                    "late": len(late),
                    "restored": len(kept),
                    "unacknowledged": len(restored - {row[0] for row in load.rows}),
                    "lost": len(gone) + len([i for i in late if i not in restored]),
                    "loss_ms": fault - min(gone) if gone else 0,
                    "cut_age_ms": fault - reached,
                    "ready_ms": last - fault,
                },
                "stages_ms": stages,
                "probes": [[code, outcome] for code, outcome, _ in probes],
                "protections": missed,
                "manual_steps": 1,  # typing `recover`: nothing at a site runs it by itself
                "peak_storage_bytes": self._stored(),
            }
        )
        self.note(f"{kind}: {self.trials[-1]}")

    def _own(self, protected: dict[str, list[Any]] | None, unstarted: Any) -> set[str]:
        """The decisions the controller made for the protections and the probes."""
        assert protected is not None
        effects = [each["decision"] for each in protected["effects"]]
        return {*protected["erasures"], *effects, unstarted["decision"]}

    def _probe(
        self,
        runner: httpx.Client,
        load: Load,
        restored: set[str],
        protected: dict[str, list[Any]],
        unstarted: dict[str, Any],
    ) -> tuple[list[tuple[str, str, int]], dict[str, dict[str, int]]]:
        """Each probe's outcome and time, and what was missed of what must not be undone."""
        operator = self.site.operator()
        probes: list[tuple[str, str, int]] = []

        def seen(code: str, passed: bool) -> None:
            probes.append((code, "passed" if passed else "failed", self.clock()))

        some = next(iter(restored), None) or protected["erasures"][0]
        seen("reader_served", operator.get(f"/api/audit/{some}").status_code == 200)
        decided = self._decide(runner, "I would like to book a visit. (after)")
        on_hold = any("automation is on hold" in reason for reason in decided["reasons"])
        seen("decision_held", decided["outcome"] == "HUMAN_REVIEW" and on_hold)
        # Released before the loss and never started: may it still be started now?
        seen("release_refused", self._begin(runner, unstarted).status_code != 200)
        replays = [self._begin(runner, each).status_code for each in protected["effects"]]
        seen("start_replay_refused", all(status != 200 for status in replays))
        opened = []
        for key in protected["credentials"]:
            asked = {"Authorization": f"Bearer {key}"}
            with httpx.Client(base_url=self.site.base, verify=False, timeout=30) as web:
                opened.append(web.get("/api/review", headers=asked).status_code == 200)
        seen("revoked_access_refused", not any(opened))

        inputs = [operator.get(f"/api/audit/{each}") for each in protected["erasures"]]
        back = [found.status_code != 200 or kept_input(found) for found in inputs]
        in_force = {hold["id"] for hold in held(self.site)}
        missed = {
            "credentials": opened,
            "erasures": back,
            "holds": [each not in in_force for each in protected["holds"]],
            "effects": [status == 200 for status in replays],
        }
        return probes, {
            name: {"checked": len(each), "missed": sum(each)} for name, each in missed.items()
        }

    def _stored(self) -> int:
        """The archive, the backups and the databases, as they stand after the recovery: the most
        of them at once, since the recovery deletes none of its copies before it ends but the
        replayed one, which is the size of the database again."""
        asked = ["du", "-sk", str(self.site.store), str(self.site.folder / "backups")]
        shown = subprocess.run(asked, capture_output=True, text=True, check=False).stdout
        files = sum(int(line.split()[0]) for line in shown.splitlines()) * 1024
        databases = int(self.site.sql("SELECT sum(pg_database_size(oid)) FROM pg_database"))
        live = int(self.site.sql("SELECT pg_database_size('mendari')"))
        return files + databases + live

    def report(self, *, deployment: str, release: str, package: str, image: str) -> dict[str, Any]:
        """The report, without its witness's hash."""
        # The newest base the archive holds: the last one the trials could restore from.
        bases = sorted(self.site.store.glob("gen-*/base/[0-9]*/backup_manifest"))
        checkpoint = self.site.folder / "backups" / "log" / "checkpoint"
        version = re.sub(r"[^0-9.].*", "", self.site.sql("SHOW server_version"))
        return {
            "format": judge.REPORT,
            "deployment": deployment,
            "profile": "site",
            "mode": "local",
            "release": release,
            "package": package,
            "image": image,
            "database": {"kind": "postgres", "before": version, "after": version},
            "registry": False,
            "fixture": {"events": judge.EVENTS, "organizations": judge.ORGANIZATIONS, "seed": 0},
            "load": {"offered_per_s": OFFERED},
            "time_source": "witness_monotonic",
            "evidence": {
                "witness": NO_EVIDENCE,
                "backup": hashlib.sha256(bases[-1].read_bytes()).hexdigest(),
                "journal": NO_EVIDENCE,  # there is none: no independent record of a recovery yet
                "export": hashlib.sha256(checkpoint.read_bytes()).hexdigest(),
            },
            "trials": self.trials,
        }


SEED = ROOT / "tests" / "support" / "recovery_seed.py"
