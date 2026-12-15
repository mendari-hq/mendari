# SPDX-License-Identifier: Apache-2.0
"""The upgrade an operator makes next, rehearsed with the exact images, on the one-machine
install (`deploy/site`), and back again (ADR-0040, "Proof and rollback"):

    MENDARI_SITE_E2E=1 uv run pytest tests/test_upgrade_rehearsal.py -n0 -p no:cacheprovider

Skipped unless asked for: it pulls two published images by digest, builds this tree's (the
candidate) and runs the whole stack with Docker, about twenty minutes. Every person, message and
namespace in it is synthetic, and its project, subnet and ports are its own.

- **The pins are the releases'.** The digest each tag serves anyone is the one pinned here, and
  the signature and the provenance on it are `release.yml`'s at that tag
  (`scripts/verify_release.py`, the identity it holds every release to). Without cosign that
  second check is skipped, and says so.
- **0.5.1, there and back.** The same marks and retry protocol: the release writes, the candidate
  writes, the release resumes. Both sets of work persist, with no restore.
- **0.5.1, cut.** The command is killed before and after each durable step, and run again.
- **0.5.0, there and back.** The same engine mark and an older retry protocol: the upgrade drains
  and the way back is a restore of its own stopped backup. The work since is kept beside, read
  with the candidate, and neither copy of it is ever given to 0.5.0.
- **0.5.0 with a registry, cut.** Its `/3` goes to `/4`, so the migration is a real one. The
  command is killed before and after each durable step, and resumed until it finishes, once.

Each transition's digests, marks, outage, refusals and invariants are printed, and written as
JSON lines to the file MENDARI_REHEARSAL_REPORT names.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest

from mendari import install
from mendari.core import audit
from mendari.hub.registry import REGISTRY_SCHEMA
from tests.conftest import ROOT
from tests.test_site_e2e import ADA, DEMO, Install, head, in_order

pytestmark = [
    pytest.mark.skipif(
        os.environ.get("MENDARI_SITE_E2E") != "1",
        reason="runs the one-machine install with Docker: set MENDARI_SITE_E2E=1 to run it",
    ),
    pytest.mark.skipif(shutil.which("docker") is None, reason="Docker is not installed"),
]

ENGINE = "ghcr.io/mendari-hq/mendari-engine"
# The images `release.yml` published, each by the digest of its index (both architectures).
PUBLISHED = {
    "0.5.0": "sha256:de70587fa1bd5dd918438b399160bc6426c24169f173b0fcb5be5230cb718931",
    "0.5.1": "sha256:3e33b983f935531764ea5adf800a4f71a4d71e96b7272d851e9c45c6ab3709f0",
}


def published(version: str) -> str:
    return f"{ENGINE}:v{version}@{PUBLISHED[version]}"


OLDER, RELEASED = published("0.5.0"), published("0.5.1")
WRITES = audit.ENGINE_SCHEMA.version
RESTORED = "restored from a backup"
LISTED = "SELECT count(*) FROM"


def verifier(version: str, work: Path) -> Any:
    """The release check's own reader (`scripts/verify_release.py`), for one release."""
    spec = importlib.util.spec_from_file_location(
        "verify_release", ROOT / "scripts" / "verify_release.py"
    )
    assert spec is not None and spec.loader is not None
    script = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = script  # its dataclasses look their module up
    spec.loader.exec_module(script)
    return script.Verifier(version=version, work=work)


def test_each_pin_is_the_digest_its_release_published(tmp_path: Path) -> None:
    for version, digest in PUBLISHED.items():
        release = verifier(version, tmp_path)
        image = release.image("mendari-engine")
        assert image == ENGINE
        assert digest in release.index(image, release.tag)
    report("the pins", digests=PUBLISHED)


@pytest.mark.skipif(
    shutil.which("cosign") is None,
    reason="cosign is not installed: no signature or provenance was checked",
)
def test_each_pin_is_signed_by_its_release(tmp_path: Path) -> None:
    for version, digest in PUBLISHED.items():
        release = verifier(version, tmp_path)
        image = release.image("mendari-engine")
        # What cosign is asked about is the digest this index gives.
        assert digest in release.index(image, release.tag)
        assert release.signer in release.signature(image, release.tag)
        assert release.signer in release.attested(image, release.tag)
    report("the pins' signatures and provenance", verified=sorted(PUBLISHED))


# -- the install, and how its command is cut -------------------------------------------------------

# A `docker` in front of the real one, which kills the whole command (its process group, this
# process in it) before or after the first call whose arguments hold $CUT_AT. Nothing the script
# would do on a failure runs, and after the call its answer is lost with it.
CUTTING_DOCKER = """#!/bin/sh
case " $* " in
*"$CUT_AT"*) ;;
*) exec "$REAL_DOCKER" "$@" ;;
esac
if [ "$CUT" = after ]; then
    "$REAL_DOCKER" "$@" </dev/null >/dev/null 2>&1 || exit
fi
echo "$CUT $CUT_AT" >"$CUT_MARK"
kill -KILL 0
"""


class Rehearsal(Install):
    """The one-machine install, on a published image, with what a rehearsal asks of it."""

    def __init__(self, folder: Path):
        super().__init__(folder)
        self.project = f"mendari-rehearsal-{os.getpid()}"
        self.environment |= {
            "COMPOSE_PROJECT_NAME": self.project,
            "SITE_SUBNET": "172.31.89.0/24",
            "SITE_PROXY_ADDRESS": "172.31.89.10",
        }
        self.tools = folder / "cutting"
        self.tools.mkdir()
        (self.tools / "docker").write_text(CUTTING_DOCKER)
        (self.tools / "docker").chmod(0o755)

    def installed(self, image: str) -> httpx.Client:
        done = self.run("install", "--answers", str(self.answers), "--image", image)
        assert done.returncode == 0, done.stdout[-3000:] + done.stderr[-3000:]
        # The first day's jobs take a backup of their own: over before anything is counted.
        status = self.folder / "backups" / ".jobs-status"
        for _ in range(90):
            if status.exists():
                break
            time.sleep(2)
        assert status.read_text().strip() == "ok", self.run("logs", "jobs").stdout[-3000:]
        self.start_identity_provider()
        operator = self.sign_in(ADA)
        operator.post("/api/notice/acknowledge")
        return operator

    def done(self, *command: str, answer: str = "") -> str:
        ran = self.run(*command, answer=answer)
        assert ran.returncode == 0, ran.stdout[-4000:] + ran.stderr[-4000:]
        return ran.stdout

    def refused(self, *command: str) -> str:
        ran = self.run(*command)
        assert ran.returncode == 1, ran.stdout[-4000:] + ran.stderr[-4000:]
        return ran.stderr

    def cut(self, when: str, at: str, *command: str) -> None:
        """The script killed `when` (before or after) it calls Docker with `at`."""
        real, mark = shutil.which("docker"), self.tools / "cut"
        assert real is not None
        mark.unlink(missing_ok=True)
        ran = subprocess.run(
            ["sh", str(self.folder / "mendari-site"), *command],
            env={
                **self.environment,
                "PATH": f"{self.tools}{os.pathsep}{os.environ['PATH']}",
                "REAL_DOCKER": real,
                "CUT": when,
                "CUT_AT": at,
                "CUT_MARK": str(mark),
            },
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=900,
            check=False,
            start_new_session=True,
        )
        assert mark.exists(), (when, at, ran.stdout[-3000:], ran.stderr[-3000:])
        assert ran.returncode == -signal.SIGKILL

    def sql(self, statement: str) -> str:
        return self.psql(statement).stdout.strip()

    def psql(self, statement: str) -> subprocess.CompletedProcess[str]:
        command = ("exec", f"{self.project}-postgres-1", "psql", "-XAtq", "-U", "mendari")
        return self.docker(*command, "-d", "mendari", "-v", "ON_ERROR_STOP=1", "-c", statement)

    def marks(self) -> tuple[str, str]:
        registry = self.sql("SELECT to_regclass('hub_meta')")
        return (
            self.sql("SELECT value FROM settings WHERE name = 'schema'"),
            self.sql("SELECT value FROM hub_meta WHERE key = 'schema'") if registry else "-",
        )

    def with_image(self, image: str, command: str) -> subprocess.CompletedProcess[str]:
        """`command` in a container of `image`, on this deployment's settings and database."""
        return subprocess.run(
            [
                *("docker", "compose", "run", "--rm", "--no-deps", "-T"),
                *("engine", "sh", "-c", command),
            ],
            cwd=self.folder,
            env={**self.environment, "MENDARI_IMAGE": image, "COMPOSE_PROGRESS": "quiet"},
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )

    def running(self) -> set[str]:
        listed = self.docker(
            *("ps", "--filter", f"label=com.docker.compose.project={self.project}"),
            *("--format", '{{.Label "com.docker.compose.service"}}'),
        )
        return set(listed.stdout.split())

    def recorded(self) -> str:
        return install.parse(self.settings())["MENDARI_IMAGE"]

    def pending(self) -> bool:
        return (self.folder / "backups" / ".upgrade-pending").exists()

    def serves_on(self, image: str) -> None:
        assert self.serves() and self.engine_image() == self.recorded() == image
        assert "Readiness: ready" in self.done("status")


@pytest.fixture
def site(tmp_path: Path) -> Iterator[Rehearsal]:
    made = Rehearsal(tmp_path)
    try:
        yield made
    finally:
        made.remove()


@pytest.fixture(scope="module")
def candidate() -> Iterator[str]:
    """This tree's image, built here and named by its digest, as a published one is."""
    tag = f"mendari-engine:rehearsal-{os.getpid()}"
    built = subprocess.run(
        ["docker", "build", "-q", "-t", tag, str(ROOT)],
        capture_output=True,
        text=True,
        timeout=1800,
        check=False,
    )
    assert built.returncode == 0, built.stderr[-3000:]
    try:
        shown = subprocess.run(
            ["docker", "image", "inspect", "--format", "{{json .RepoDigests}}", tag],
            capture_output=True,
            text=True,
            check=True,
        )
        digests = json.loads(shown.stdout) or []
        # Docker's older image store gives an image a digest only when a registry holds it.
        assert digests, "this Docker names no local build by digest: use its containerd store"
        yield f"{tag}@{digests[0].split('@')[1]}"
    finally:
        subprocess.run(["docker", "image", "rm", tag], capture_output=True, check=False)


# -- the work, and what must hold of it ------------------------------------------------------------


@dataclass
class Work:
    """Synthetic work one release wrote: its decisions (each waits for a person), the one made
    with an Idempotency-Key, and the one whose review was resolved."""

    key: str
    body: dict[str, Any]
    keyed: str
    waiting: list[str]
    resolved: str

    @property
    def ids(self) -> list[str]:
        return [self.keyed, *self.waiting, self.resolved]


def decide(operator: httpx.Client, body: dict[str, Any], **headers: str) -> httpx.Response:
    answer = operator.post(f"/api/agents/{DEMO}/decide", json=body, headers=headers)
    assert answer.status_code == 200, answer.text
    assert answer.json()["outcome"] == "HUMAN_REVIEW"
    return answer


def write(operator: httpx.Client, name: str) -> Work:
    def body(n: int) -> dict[str, Any]:
        return {"message": {"body": f"Can I get a refill of my usual prescription? ({name} {n})"}}

    key = f"rehearsal-{name}"
    keyed = decide(operator, body(0), **{"Idempotency-Key": key}).json()["id"]
    made = [decide(operator, body(n)).json()["id"] for n in (1, 2, 3)]
    review = {
        "final_label": "refill",
        "reviewer": ADA[2],
        "texts": {"acknowledgement": "withhold"},
    }
    resolved = operator.post(f"/api/review/{made[-1]}", json=review)
    assert resolved.status_code == 200, resolved.text
    return Work(key, body(0), keyed, made[:-1], made[-1])


def held(site: Rehearsal) -> list[dict[str, Any]]:
    """The holds in force, read with the release installed."""
    listed: list[dict[str, Any]] = json.loads(site.done("holds"))
    return listed


def persists(site: Rehearsal, operator: httpx.Client, hold: str, *written: Work) -> dict[str, Any]:
    """Every piece of `written` is served as it was left, the hold still holds, and the audit
    trail verifies: what is asked after every switch. The trail's verification."""
    waiting = {row["id"] for row in operator.get("/api/review", params={"limit": 500}).json()}
    decisions = site.sql(f"{LISTED} decisions")
    for work in written:
        for decision in work.ids:
            assert operator.get(f"/api/audit/{decision}").status_code == 200, decision
        assert {work.keyed, *work.waiting} <= waiting and work.resolved not in waiting
        again = decide(operator, work.body, **{"Idempotency-Key": work.key})
        assert again.json()["id"] == work.keyed, "a key's work was done again"
        assert again.headers["idempotent-replayed"] == "true"
    assert site.sql(f"{LISTED} decisions") == decisions
    assert hold in {each["id"] for each in held(site)}
    verified = head(site.done("verify"))
    assert verified["ok"] is True
    return verified


def fenced(site: Rehearsal) -> int:
    """The chained rows of an older writer the database holds, after one more tried: the
    trigger refuses it, and its transaction keeps nothing."""
    events = site.sql(f"{LISTED} audit_events")
    stale = site.psql(
        "BEGIN; INSERT INTO audit_events "
        "(decision_id, event, payload, created_at, prev_hash, hash, writer) "
        "SELECT decision_id, event, payload, created_at, hash, 'stale', "
        f"{WRITES - 1} FROM audit_events ORDER BY seq DESC LIMIT 1; COMMIT"
    )
    assert stale.returncode != 0 and "stop this engine" in stale.stderr, stale.stderr
    assert site.sql(f"{LISTED} audit_events") == events
    return int(site.sql(f"{LISTED} audit_events WHERE writer IS DISTINCT FROM {WRITES}"))


@dataclass
class Outage:
    """How long the front did not answer, asked five times a second."""

    seconds: float = 0.0
    over: threading.Event = field(default_factory=threading.Event)

    def watch(self, base: str) -> None:
        since: float | None = None
        with httpx.Client(verify=False, timeout=2) as web:
            while not self.over.is_set():
                asked = time.monotonic()
                try:
                    up = web.get(f"{base}/api/health").status_code == 200
                except httpx.HTTPError:
                    up = False
                if not up and since is None:
                    since = asked
                if up and since is not None:
                    self.seconds += time.monotonic() - since
                    since = None
                self.over.wait(0.2)
        if since is not None:
            self.seconds += time.monotonic() - since


@contextmanager
def watched(site: Rehearsal) -> Iterator[Outage]:
    outage = Outage()
    watcher = threading.Thread(target=outage.watch, args=(site.base,), daemon=True)
    watcher.start()
    try:
        yield outage
    finally:
        outage.over.set()
        watcher.join(timeout=10)


def report(transition: str, **found: Any) -> None:
    line = json.dumps({"transition": transition, **found})
    print(line)
    where = os.environ.get("MENDARI_REHEARSAL_REPORT")
    if where:
        with Path(where).open("a", encoding="utf-8") as kept:
            kept.write(line + "\n")


# -- the same retry protocol: 0.5.1 ----------------------------------------------------------------


def test_the_published_release_upgrades_and_comes_back_with_both_sets_of_work(
    site: Rehearsal, candidate: str
) -> None:
    operator = site.installed(RELEASED)
    site.done("hold", "a rehearsal")
    (hold,) = [each["id"] for each in held(site)]
    before = write(operator, "before")
    marks = site.marks()

    with watched(site) as forward:
        told = site.done("upgrade", "--image", candidate)
    assert "Nothing needed migrating" in told and "Stopping the version running" not in told
    site.serves_on(candidate)
    persists(site, operator, hold, before)
    after = write(operator, "after")
    newer = persists(site, operator, hold, before, after)
    assert site.marks() == marks and fenced(site) == 0
    report(
        "0.5.1 to the candidate",
        source=RELEASED,
        target=candidate,
        marks=marks,
        outage_s=round(forward.seconds, 1),
        refusals=["a chained write by an older writer"],
        events=newer["events"],
    )

    with watched(site) as back:
        told = site.done("rollback")
    assert "can open the database as it is now (read-only)" in told
    site.serves_on(RELEASED)
    older = persists(site, operator, hold, before, after)
    assert older["events"] >= newer["events"]  # no restore: nothing written was lost
    resumed = write(operator, "resumed")
    last = persists(site, operator, hold, before, after, resumed)
    assert site.marks() == marks and fenced(site) == 0
    assert "mendari_before_" not in site.sql("SELECT datname FROM pg_database")
    report(
        "the candidate back to 0.5.1",
        source=candidate,
        target=RELEASED,
        marks=marks,
        outage_s=round(back.seconds, 1),
        refusals=["a chained write by an older writer"],
        events=last["events"],
    )


def test_an_upgrade_in_place_cut_at_each_durable_step_finishes_when_run_again(
    site: Rehearsal, candidate: str
) -> None:
    operator = site.installed(RELEASED)
    site.done("hold", "a rehearsal")
    (hold,) = [each["id"] for each in held(site)]
    work = write(operator, "before")
    marks = site.marks()
    upgrade = ("upgrade", "--image", candidate)
    backup, switch = "/jobs.sh backup", "mendari.install image --dir"
    # What .env names after each cut. What was serving always still serves: nothing is stopped.
    cuts = [
        ("before", backup, RELEASED),
        ("after", backup, RELEASED),
        ("before", switch, RELEASED),
        ("after", switch, candidate),
    ]
    for when, step, recorded in cuts:
        backups = len(site.backups())
        site.cut(when, step, *upgrade)
        assert site.recorded() == recorded, (when, step)
        assert site.engine_image() == RELEASED and site.serves(), (when, step)
        assert not site.pending() and site.marks() == marks
        assert len(site.backups()) == backups + ((when, step) != cuts[0][:2])
        persists(site, operator, hold, work)
    # The image is recorded and the one before still serves: the same command finishes it, and
    # what does not finish it names what does.
    for command in ((*upgrade, "--check"), ("rollback",)):
        assert "./mendari-site start" in site.refused(*command), command
    told = site.done(*upgrade)
    assert f"{candidate} is recorded, and {RELEASED} still serves: starting the one recorded" in (
        told
    )
    site.serves_on(candidate)
    persists(site, operator, hold, work)
    # The way back cut at the same point: run again it names `start`, which finishes it.
    site.cut("after", switch, "rollback")
    assert site.recorded() == RELEASED and site.engine_image() == candidate and site.serves()
    assert "./mendari-site start" in site.refused("rollback")
    site.done("start")
    site.serves_on(RELEASED)
    # Cut once the new version was asked to start: what is left is only to see that it serves.
    site.cut("after", "up -d --remove-orphans", *upgrade)
    assert site.recorded() == candidate
    told = site.done(*upgrade)
    assert f"Already on {candidate}" in told
    site.serves_on(candidate)
    assert "Nothing to do" in site.done(*upgrade)
    verified = persists(site, operator, hold, work, write(operator, "after"))
    assert site.marks() == marks and fenced(site) == 0
    report(
        "0.5.1 to the candidate, cut",
        source=RELEASED,
        target=candidate,
        marks=marks,
        cuts=[f"{when} {step}" for when, step, _ in cuts]
        + [f"after {switch} (rollback)", "after up"],
        events=verified["events"],
    )


# -- the retry protocol's change: 0.5.0 ------------------------------------------------------------


def test_the_release_before_the_retry_change_upgrades_and_comes_back_by_restore(
    site: Rehearsal, candidate: str
) -> None:
    operator = site.installed(OLDER)
    site.done("hold", "a rehearsal")
    (hold,) = [each["id"] for each in held(site)]
    before = write(operator, "before")
    at_upgrade = persists(site, operator, hold, before)
    marks = site.marks()

    with watched(site) as forward:
        told = site.done("upgrade", "--image", candidate)
    in_order(told, "Retry cutover 0.5.0 to ", "5 of 9. Stopping", "The store marks are unchanged")
    site.serves_on(candidate)
    dump = site.note()["backup"]
    operator = site.sign_in(ADA)
    persists(site, operator, hold, before)
    after = write(operator, "after")
    newer = persists(site, operator, hold, before, after)
    assert site.marks() == marks and fenced(site) == 0

    # The same engine mark does not let 0.5.0 have the candidate's retry records back.
    unchanged = site.settings()
    assert f"rollback --restore backups/{dump}" in site.refused("rollback")
    assert "cannot safely read later retry records" in site.refused("upgrade", "--image", OLDER)
    assert site.settings() == unchanged
    site.serves_on(candidate)
    report(
        "0.5.0 to the candidate",
        source=OLDER,
        target=candidate,
        marks=marks,
        outage_s=round(forward.seconds, 1),
        refusals=["a plain rollback", "an upgrade aimed at 0.5.0"],
        events=newer["events"],
    )

    with watched(site) as back:
        told = site.done("rollback", "--restore", f"backups/{dump}", "--yes")
    site.serves_on(OLDER)
    # 0.5.0 serves what it wrote, as it was at the upgrade's stopped backup.
    assert head(told)["events"] >= at_upgrade["events"]
    operator = site.sign_in(ADA)
    persists(site, operator, hold, before)
    assert {each["reason"] for each in held(site)} == {"a rehearsal", RESTORED}
    assert operator.get(f"/api/audit/{after.keyed}").status_code == 404
    write(operator, "resumed")
    assert fenced(site) == 0

    # The work since is kept beside, whole, and verifies with the release that wrote it.
    (kept,) = re.findall(r"^    \./mendari-site forget (mendari_before_\d+)$", told, re.M)
    url = f"postgresql://mendari:$POSTGRES_PASSWORD@postgres:5432/{kept}"
    verified = site.with_image(candidate, f'mendari audit verify --db "{url}"')
    assert verified.returncode == 0, verified.stderr[-3000:]
    assert head(verified.stdout)["events"] >= newer["events"]
    exported = site.with_image(candidate, f'mendari audit export --db "{url}"')
    assert exported.returncode == 0, exported.stderr[-3000:]
    for decision in (*before.ids, *after.ids):
        assert decision in exported.stdout

    # Neither its stopped copy nor that copy under another name is ever given to 0.5.0.
    (newest,) = [name for name in site.backups() if name.endswith("-after-0.5.0.dump")]
    renamed = "mendari-20200101T000000Z.dump"
    shutil.copyfile(site.folder / "backups" / newest, site.folder / "backups" / renamed)
    databases = site.sql("SELECT count(*) FROM pg_database")
    for name in (newest, renamed):
        assert "retry" in site.refused("restore", f"backups/{name}", "--yes").lower()
        site.serves_on(OLDER)
    assert site.sql("SELECT count(*) FROM pg_database") == databases
    report(
        "the candidate back to 0.5.0, by restore",
        source=candidate,
        target=OLDER,
        marks=site.marks(),
        outage_s=round(back.seconds, 1),
        refusals=["the newer dump", "the newer dump renamed"],
        events=persists(site, operator, hold, before)["events"],
    )


def test_a_cutover_cut_at_each_durable_step_is_never_mixed_and_finishes_once(
    site: Rehearsal, candidate: str
) -> None:
    operator = site.installed(OLDER)
    # A registry in the same database, as 0.5.0 makes one: at /3, which the candidate migrates.
    claim = (
        "mendari registry claim --namespace {} --org default --reason synthetic "
        '--db "$DATABASE_URL"'
    )
    claimed = site.with_image(OLDER, claim.format("rehearsal"))
    assert claimed.returncode == 0, claimed.stderr[-3000:]
    site.done("hold", "a rehearsal")
    (hold,) = [each["id"] for each in held(site)]
    work = write(operator, "before")
    persists(site, operator, hold, work)
    engine, older = site.marks()
    newer = f"mendari-registry/{REGISTRY_SCHEMA.version}"
    assert older == "mendari-registry/3" and newer != older
    claims = site.sql(f"{LISTED} hub_events")

    first, resume = ("upgrade", "--image", candidate), ("upgrade", "--resume")
    drain, finish = "/site/upgrade.py drain", "/site/upgrade.py finish"
    dump, migrate, switch = (
        "jobs upgrade-backup",
        "run --rm -T migrate",
        "mendari.install image --dir",
    )
    # Each cut, the registry's mark it leaves and the image .env names. The first is cut in the
    # command itself, and each later one in the resumption of the cut before it.
    cuts = [
        ("after", drain, older, OLDER),
        ("before", dump, older, OLDER),
        ("after", dump, older, OLDER),
        ("before", migrate, older, OLDER),
        ("after", migrate, newer, OLDER),
        ("before", switch, newer, OLDER),
        ("after", switch, newer, candidate),
    ]
    # The transaction that wrote the registry's mark: another migration would write it again.
    marked_by = "SELECT xmin FROM hub_meta WHERE key = 'schema'"
    pinned = migration = ""
    with watched(site) as outage:
        for at, (when, step, registry, recorded) in enumerate(cuts):
            site.cut(when, step, *(resume if at else first))
            where = (when, step)
            assert site.marks() == (engine, registry) and site.recorded() == recorded, where
            assert site.pending(), where
            if at:  # cut after the drain was recorded and before the stop, 0.5.0 still serves
                assert site.running() - {"postgres"} == set(), where
            # No way round it: nothing starts, and nothing else is switched to.
            for command in (("start",), first, ("rollback",), ("backup",)):
                assert "--resume" in site.refused(*command), (where, command)
            checked = site.done(*resume, "--check")
            assert f"mendari-registry: /{registry[-1]}, " in checked, where
            assert site.marks() == (engine, registry) and site.recorded() == recorded, where
            if step in (migrate, switch):
                # One stopped backup is pinned, and it is the one kept to the end.
                pinned = pinned or site.note()["backup"]
                assert site.note()["backup"] == pinned and pinned in site.backups(), where
            if registry == newer:
                migration = migration or site.sql(marked_by)
                # 0.5.0, started by hand here, is refused and leaves nothing.
                events = site.sql(f"{LISTED} hub_events")
                stale = site.with_image(OLDER, claim.format("stale"))
                assert stale.returncode != 0 and newer in stale.stderr, (where, stale.stderr)
                assert site.sql(f"{LISTED} hub_events") == events, where
        # The last: the record is finished, and nothing was started. The command finishes it.
        site.cut("after", finish, *resume)
        assert not site.pending() and site.recorded() == candidate
        assert site.running() - {"postgres"} == set()
        told = site.done(*first)
        assert f"Already on {candidate}, which is not serving: starting it." in told
    site.serves_on(candidate)
    assert "Nothing to do" in site.done(*first)
    assert site.note()["backup"] == pinned
    assert site.marks() == (engine, newer) and site.sql(f"{LISTED} hub_events") == claims
    assert migration and site.sql(marked_by) == migration  # migrated once, by the cut command
    assert site.sql("SELECT count(*) FROM hub_log_leaves WHERE leaf = 0") == "1"  # its log is open
    operator = site.sign_in(ADA)
    persists(site, operator, hold, work)
    verified = persists(site, operator, hold, work, write(operator, "after"))
    assert fenced(site) == 0
    registry_chain = site.with_image(candidate, 'mendari registry verify --db "$DATABASE_URL"')
    assert registry_chain.returncode == 0, registry_chain.stderr[-3000:]
    report(
        "0.5.0 with a registry to the candidate, cut",
        source=OLDER,
        target=candidate,
        marks=[engine, f"{older} to {newer}"],
        outage_s=round(outage.seconds, 1),  # every cut and the checks after it included
        cuts=[f"{when} {step}" for when, step, *_ in cuts] + [f"after {finish}"],
        refusals=["start", "a fresh upgrade", "rollback", "backup", "0.5.0 on the migrated store"],
        events=verified["events"],
    )
