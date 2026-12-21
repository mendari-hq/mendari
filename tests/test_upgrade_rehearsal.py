# SPDX-License-Identifier: Apache-2.0
"""The upgrade an operator makes next, rehearsed with the exact images, on the one-machine
install (`deploy/site`), and back again (ADR-0040, "Proof and rollback"):

    MENDARI_SITE_E2E=1 uv run pytest tests/test_upgrade_rehearsal.py -n0 -p no:cacheprovider

Skipped unless asked for: it pulls the latest published image by digest, builds this tree's (the
candidate) and runs the whole stack with Docker, for tens of minutes. Every person, message and
namespace in it is synthetic, and its project, subnet and ports are its own.
After publication, set MENDARI_REHEARSAL_DIGEST to the SHA-256 index digest from the
release run while on its tag. Both images must then verify, with no local build or fallback.

- **The pin is the release's.** The digest its tag serves anyone is the one pinned here, and
  the signature and the provenance on it are `release.yml`'s at that tag
  (`scripts/verify_release.py`, the identity it holds every release to). Without cosign that
  second check is skipped, and says so.
- **There and back.** The same marks and retry protocol: the release writes, the candidate
  writes, the release resumes. Both sets of work persist, with no restore, and each version
  replays the other's decisions from their own records.
- **Cut.** The command is killed before and after each durable step, and run again.
- **Beside a registry that signed.** No restore is taken, a second build replaces the first, and
  a plain rollback goes back to it, with every decision kept.
- **Both stores, signed.** A separate loopback-only PostgreSQL instance holds what the signed
  release writes: a restored dump serves it again, and it refuses a catalog it does not know
  (`tests/support/released_layout.py`, whose proof `tests/test_previous_layout.py` holds).

It starts from that release alone (`tests/support/older.py`), and a new release takes its place.
Nothing between the two migrates now, so no run here stops the engine, migrates with the images
or goes back by a restore: `tests/test_site_upgrade.py`, `tests/test_site_cutover.py` and
`tests/test_deploy.py` hold those steps with stores made by hand and a stand-in Docker. Those of
the last crossing, 0.5.2 to `/6`, are in this file at the tag `v0.6.0` and recorded in
notes/plans/e6-engine-6.md. The release that raises a mark next brings its own, beside the signed
crossing below, which waits for it.

Each transition's digests, marks, outage, refusals and invariants are printed, and written as
JSON lines to the file MENDARI_REHEARSAL_REPORT names.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import threading
import time
from base64 import b64encode
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest
from scripts import check_provenance, check_release, previous_suite, verify_release

from mendari import __version__, install
from mendari.core import audit
from mendari.hub.registry import REGISTRY_SCHEMA
from tests.conftest import ROOT
from tests.support.older import LATEST, LATEST_REGISTRY_MARK
from tests.test_site_e2e import ADA, DEMO, Install, head, newer_source

pytestmark = [
    pytest.mark.skipif(
        os.environ.get("MENDARI_SITE_E2E") != "1",
        reason="runs the one-machine install with Docker: set MENDARI_SITE_E2E=1 to run it",
    ),
    pytest.mark.skipif(shutil.which("docker") is None, reason="Docker is not installed"),
]

ENGINE = "ghcr.io/mendari-hq/mendari-engine"
# The image `release.yml` published, by the digest of its index (both architectures): the one
# whose signature and provenance `scripts/check_provenance.py` holds.
RELEASED = f"{ENGINE}:v{LATEST.version}@{check_provenance.IMAGE_DIGEST}"
WRITES = audit.ENGINE_SCHEMA.version
# The release's two marks, by number.
MARKS = int(LATEST.mark.split("/")[1]), int(LATEST_REGISTRY_MARK.split("/")[1])
LISTED = "SELECT count(*) FROM"


def verifier(work: Path) -> verify_release.Verifier:
    """The release check's own reader (`scripts/verify_release.py`), for that release."""
    return verify_release.Verifier(
        version=LATEST.version, work=work, expected_commit=check_provenance.released()["commit"]
    )


def verified_image(release: verify_release.Verifier, digest: str) -> str:
    """Pin one verified index. Neither a moved tag nor a different build can stand in."""
    if not check_release.DIGEST.fullmatch(digest) or not release.expected_commit:
        raise verify_release.Wrong("a pinned index digest and release commit are required")
    release.index(ENGINE, release.tag)
    served, _ = release.indexed(ENGINE, release.tag, "the rehearsal was")
    if served != digest:
        raise verify_release.Wrong("the release tag no longer serves the supplied digest")
    release.signature(ENGINE, release.tag)
    release.attested(ENGINE, release.tag)
    return f"{ENGINE}:{release.tag}@{digest}"


def published_candidate(work: Path, digest: str) -> str:
    """Use the just-published tag, before advancing the test baseline to it."""
    if verify_release.release_number(__version__) <= verify_release.release_number(LATEST.version):
        raise verify_release.Wrong("the candidate must be newer than the predecessor")
    head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    if check_release.version_problems(f"v{__version__}", root=ROOT, head=head):
        raise verify_release.Wrong("the candidate must match the checked-out tag")
    candidate = verify_release.Verifier(version=__version__, work=work, expected_commit=head)
    source = verified_image(verifier(work), check_provenance.IMAGE_DIGEST)
    target = verified_image(candidate, digest)
    report("published images verified", source=source, target=target, commit=head)
    return target


def test_the_pin_is_the_digest_its_release_published(tmp_path: Path) -> None:
    release = verifier(tmp_path)
    image = release.image("mendari-engine")
    assert image == ENGINE
    assert check_provenance.IMAGE_DIGEST in release.index(image, release.tag)
    report("the pin", image=RELEASED)


@pytest.mark.skipif(
    shutil.which("cosign") is None,
    reason="cosign is not installed: no signature or provenance was checked",
)
def test_the_pin_is_signed_by_its_release(tmp_path: Path) -> None:
    release = verifier(tmp_path)
    assert verified_image(release, check_provenance.IMAGE_DIGEST) == RELEASED
    report("the pin's signature and provenance", verified=RELEASED)


@pytest.mark.skipif(shutil.which("cosign") is None, reason="the signed image requires cosign")
def test_the_signed_release_keeps_both_stores_through_a_restore_and_refuses_another_catalog(
    tmp_path: Path,
) -> None:
    """Only the signed release and a new network-isolated database. No writer mark changes."""
    from tests.support import released_layout

    image = verified_image(verifier(tmp_path), check_provenance.IMAGE_DIGEST)
    assert image == RELEASED
    postgres = json.loads((ROOT / "tests/baselines/postgres.json").read_bytes())["image"]
    result = released_layout.rehearse(image, postgres, LATEST.version, marks=MARKS)
    report(
        "the signed release's stores and their restore", image=image, postgres=postgres, **result
    )


@pytest.mark.skipif(
    LATEST.mark == audit.ENGINE_SCHEMA.mark and REGISTRY_SCHEMA.mark == LATEST_REGISTRY_MARK,
    reason="this tree writes the release's marks: there is none to cross yet",
)
@pytest.mark.skipif(shutil.which("cosign") is None, reason="the signed image requires cosign")
def test_the_signed_release_across_the_mark_is_fenced_refused_and_restored(
    tmp_path: Path, candidate: str
) -> None:
    """The signed release's two stores, migrated by the candidate under an engine of the release.
    The proof `tests/support/signed_crossing.py` saves."""
    from tests.support import released_layout, signed_crossing

    image = verified_image(verifier(tmp_path), check_provenance.IMAGE_DIGEST)
    assert image == RELEASED
    postgres = json.loads((ROOT / "tests/baselines/postgres.json").read_bytes())["image"]
    new = (WRITES, REGISTRY_SCHEMA.version)
    runs = [released_layout.cross(image, candidate, postgres, old=MARKS, new=new)]
    report(
        "the signed release across the mark",
        source=image,
        target=candidate,
        postgres=postgres,
        runs=runs,
    )
    if signed_crossing.writing():
        assert "MENDARI_REHEARSAL_DIGEST" not in os.environ, "the candidate is a local build"
        signed_crossing.write(
            previous_suite.release(),
            image=image,
            candidate=candidate,
            postgres=postgres,
            runs=runs,
        )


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
        command = ("exec", self.database, "psql", "-XAtq", "-U", "mendari")
        return self.docker(*command, "-d", "mendari", "-v", "ON_ERROR_STOP=1", "-c", statement)

    def marks(self) -> tuple[str, str]:
        registry = self.sql("SELECT to_regclass('hub_meta')")
        return (
            self.sql("SELECT value FROM settings WHERE name = 'schema'"),
            self.sql("SELECT value FROM hub_meta WHERE key = 'schema'") if registry else "-",
        )

    @property
    def database(self) -> str:
        return f"{self.project}-postgres-1"

    def compose(self, *command: str) -> str:
        """Docker Compose as a person runs it by hand in the install's folder."""
        ran = subprocess.run(
            ["docker", "compose", *command],
            cwd=self.folder,
            env=self.environment,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=600,
            check=False,
        )
        assert ran.returncode == 0, ran.stdout[-3000:] + ran.stderr[-3000:]
        return ran.stdout

    def running(self) -> list[str]:
        return sorted(self.compose("ps", "--services", "--status", "running").split())

    def in_engine(self, command: str) -> subprocess.CompletedProcess[str]:
        """A shell command beside the engine that serves, with its settings."""
        return self.docker("exec", f"{self.project}-engine-1", "sh", "-c", command)

    def postgres_image(self) -> str:
        told = (self.folder / "docker-compose.yml").read_text()
        return next(
            line.split("image:")[1].strip()
            for line in told.splitlines()
            if "image: postgres:" in line
        )

    def databases(self) -> list[str]:
        return sorted(self.sql("SELECT datname FROM pg_database").split())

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


@contextmanager
def built(tag: str, source: Path) -> Iterator[str]:
    """The engine's image built from `source`, named by its digest, removed at the end."""
    made = subprocess.run(
        ["docker", "build", "-q", "-t", tag, str(source)],
        capture_output=True,
        text=True,
        timeout=1800,
        check=False,
    )
    assert made.returncode == 0, made.stderr[-3000:]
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


@pytest.fixture(scope="module")
def candidate(tmp_path_factory: pytest.TempPathFactory) -> Iterator[str]:
    """Test the signed release when requested. Otherwise build this tree locally."""
    if "MENDARI_REHEARSAL_DIGEST" in os.environ:
        work = tmp_path_factory.mktemp("published")
        yield published_candidate(work, os.environ["MENDARI_REHEARSAL_DIGEST"])
        return
    with built(f"mendari-engine:rehearsal-{os.getpid()}", ROOT) as image:
        yield image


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


# -- there and back, and cut ----------------------------------------------------------------------


def scanned(site: Rehearsal) -> dict[str, Any]:
    """The version that serves replays every decision of the database from its own record,
    whichever of the two wrote it: none older than the records, none changed, none unreadable."""
    ran = site.in_engine('mendari audit replay --db "$DATABASE_URL" --all-orgs')
    assert ran.returncode == 0, ran.stdout[-3000:] + ran.stderr[-3000:]
    summary: dict[str, Any] = json.loads(ran.stdout.splitlines()[-1])
    assert set(summary["counts"]) <= {"same", "no_policy"}, summary
    assert str(summary["rows"]) == site.sql(f"{LISTED} decisions"), summary
    assert summary["rows"] == summary["authenticated"] == sum(summary["counts"].values()), summary
    return summary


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
    scan = scanned(site)
    report(
        f"{LATEST.version} to the candidate",
        source=RELEASED,
        target=candidate,
        marks=marks,
        outage_s=round(forward.seconds, 1),
        refusals=["a chained write by an older writer"],
        scan=scan,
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
        f"the candidate back to {LATEST.version}",
        source=candidate,
        target=RELEASED,
        marks=marks,
        outage_s=round(back.seconds, 1),
        refusals=["a chained write by an older writer"],
        scan=scanned(site),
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
        f"{LATEST.version} to the candidate, cut",
        source=RELEASED,
        target=candidate,
        marks=marks,
        cuts=[f"{when} {step}" for when, step, _ in cuts]
        + [f"after {switch} (rollback)", "after up"],
        events=verified["events"],
    )


# -- forward repair, beside a registry that signed ------------------------------------------------


def everything(site: Rehearsal) -> dict[str, Any]:
    """What a refusal that says "Nothing was changed" must leave as it was."""
    backups = site.folder / "backups"
    return {
        "settings": site.settings(),
        "backups": {
            path.name: path.read_bytes()
            for path in sorted(backups.glob("*.dump")) + sorted(backups.glob(".upgrade*"))
        },
        "marks": site.marks(),
        "databases": site.databases(),
        "rows": [site.sql(f"{LISTED} {table}") for table in ("audit_events", "decisions", "notes")],
        "containers": sorted(site.compose("ps", "-a", "-q").split()),
        "running": site.running(),
    }


def test_a_signed_registry_is_never_restored_over_and_a_second_build_takes_the_firsts_place(
    site: Rehearsal, candidate: str, tmp_path: Path
) -> None:
    operator = site.installed(RELEASED)
    with (site.folder / ".env").open("a", encoding="utf-8") as settings:
        settings.write(
            "MENDARI_REGISTRY=on\n"
            f"MENDARI_REGISTRY_SIGNING_KEY={b64encode(os.urandom(32)).decode()}\n"
            f"MENDARI_REGISTRY_LOG_KEY={b64encode(os.urandom(32)).decode()}\n"
            "MENDARI_REGISTRY_LOG_ORIGIN=registry.stmarys.example/mendari/registry-log\n"
        )
    site.done("start")
    site.done("hold", "a rehearsal")
    (hold,) = [each["id"] for each in held(site)]
    work = write(operator, "before")
    for _ in range(60):
        if int(site.sql(f"{LISTED} hub_log_heads")):
            break
        time.sleep(2)
    heads = site.sql("SELECT note FROM hub_log_heads ORDER BY size, time")
    assert heads, "the registry signed no head"
    marks = (LATEST.mark, LATEST_REGISTRY_MARK)
    assert site.marks() == marks

    told = site.done("upgrade", "--image", candidate)
    assert "Nothing needed migrating" in told and "Stopping the version running" not in told
    assert site.marks() == marks
    site.serves_on(candidate)
    after = write(operator, "after")
    persists(site, operator, hold, work, after)

    # No backup takes the signed log's place. A rollback needs none, and says so.
    backup = site.backups()[-1]
    everywhere = everything(site)
    for command, says in (
        (("restore", f"backups/{backup}", "--yes"), "the registry log has signed"),
        (("rollback", "--restore", f"backups/{backup}", "--yes"), "go back without --restore"),
    ):
        assert says in site.refused(*command), command
        assert everything(site) == everywhere, command

    # A second build of the same marks takes the first one's place, and goes back to it.
    with built(f"mendari-engine:repair-{os.getpid()}", newer_source(tmp_path)) as repaired:
        with watched(site) as outage:
            told = site.done("upgrade", "--image", repaired)
        assert "Nothing needed migrating" in told and "Stopping the version running" not in told
        site.serves_on(repaired)
        resumed = write(operator, "repaired")
        persists(site, operator, hold, work, after, resumed)
        site.done("rollback")
        site.serves_on(candidate)
        last = persists(site, operator, hold, work, after, resumed)
        assert site.marks() == marks
        assert site.sql("SELECT note FROM hub_log_heads ORDER BY size, time").startswith(heads)
        report(
            "a second build in place of the first beside a signed registry, and back",
            source=candidate,
            target=repaired,
            marks=marks,
            outage_s=round(outage.seconds, 1),
            refusals=["restore", "rollback --restore"],
            scan=scanned(site),
            events=last["events"],
        )
        # While the second build's name is still there: nothing of it outlives the site.
        site.remove()
