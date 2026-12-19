# SPDX-License-Identifier: Apache-2.0
"""The upgrade an operator makes next, rehearsed with the exact images, on the one-machine
install (`deploy/site`), across the raise of the engine's mark and back by a restore
(ADR-0040, "Proof and rollback"; `notes/plans/e6-engine-6.md`, section 6):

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
- **Each step refused, or its reply lost.** Every row of section 6's table, on one install: what
  is left, what the command says, and the one way on. With it the stale backup: an engine
  started by hand while the upgrade is pending decides, and its work is in the renewed backup.
- **Each step cut.** The command is killed before and after each durable step, and run again.
- **Back by a restore.** A plain rollback is refused and changes nothing. The restore returns the
  upgrade's own backup, an erasure made since is listed by the command the script prints and
  made again, and the old dump is followed until it expires.
- **Forward repair.** Beside a registry that signed, no restore is taken, and a second build of
  the new mark replaces the first with every decision kept.
- **Both stores, signed.** A separate loopback-only PostgreSQL instance exercises the signed
  release on the two queue indexes of `/5`'s revision 1, and then across the mark: the candidate
  migrates what the signed release wrote, which refuses it and is fenced, and a restored dump
  serves it again (`tests/support/released_layout.py`, whose proof
  `tests/test_previous_layout.py` holds).

It starts from that release alone (`tests/support/older.py`), and a new release takes its place.
At equal marks these rehearsals have nothing to cross: whoever moves the pin rewrites them. The
stand-ins, with both shapes of the marks, are in `tests/test_site_upgrade.py`,
`tests/test_site_cutover.py` and `tests/test_deploy.py`.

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
LISTED = "SELECT count(*) FROM"
# The other client a rehearsal connects to the site's database, by its application's name.
CLIENT = "rehearsal"
CONNECTED = f"{LISTED} pg_stat_activity WHERE application_name = '{CLIENT}'"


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
def test_the_signed_reader_extends_and_restores_both_stores_across_the_queue_layout(
    tmp_path: Path,
) -> None:
    """Only the signed release and a new network-isolated database. No writer mark changes."""
    from tests.support import released_layout

    image = verified_image(verifier(tmp_path), check_provenance.IMAGE_DIGEST)
    assert image == RELEASED
    postgres = json.loads((ROOT / "tests/baselines/postgres.json").read_bytes())["image"]
    result = released_layout.rehearse(image, postgres, LATEST.version)
    report("published queue expansion and return", image=image, postgres=postgres, **result)


@pytest.mark.skipif(shutil.which("cosign") is None, reason="the signed image requires cosign")
def test_the_signed_release_across_the_mark_is_fenced_refused_and_restored(
    tmp_path: Path, candidate: str
) -> None:
    """The signed release's two stores, at each of its mark's layouts, migrated by the candidate
    under an engine of the release. The proof `tests/support/signed_crossing.py` saves."""
    from tests.support import released_layout, signed_crossing

    image = verified_image(verifier(tmp_path), check_provenance.IMAGE_DIGEST)
    assert image == RELEASED
    postgres = json.loads((ROOT / "tests/baselines/postgres.json").read_bytes())["image"]
    old, registry = LATEST.mark.split("/")[1], LATEST_REGISTRY_MARK.split("/")[1]
    runs = [
        released_layout.cross(
            image,
            candidate,
            postgres,
            old=(int(old), int(registry)),
            new=(WRITES, REGISTRY_SCHEMA.version),
            revision=revision,
        )
        for revision in (0, 1)
    ]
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

# A `docker` in front of the real one, and the faults planned for it ($FAULTS), taken in order:
# the first call whose arguments hold the next one's words meets it.
#   kill-before, kill-after   the whole command (its process group, this process in it) is killed
#                             before or after the call: nothing the script would do on a failure
#                             runs, and after the call its answer is lost with it
#   refuse, lose              the call fails, not made, or made and its reply lost
#   then                      the call is made, and a planned script runs before the next one
FAULTY_DOCKER = """#!/bin/sh
fault=
for next in "$FAULTS"/*; do
    [ ! -f "$next" ] || fault=$next
    break
done
[ -n "$fault" ] || exec "$REAL_DOCKER" "$@"
{ read -r kind; read -r at; } <"$fault"
case " $* " in
*"$at"*) ;;
*) exec "$REAL_DOCKER" "$@" ;;
esac
met=$FAULTS.met/${fault##*/}
mv "$fault" "$met"
case $kind in
refuse)
    echo "docker: refused by the rehearsal" >&2
    exit 1
    ;;
kill-before) ;;
then)
    "$REAL_DOCKER" "$@"
    code=$?
    sed 1,2d "$met" | sh >&2 || echo "the planned script failed" >>"$FAULTS.met/failed"
    exit "$code"
    ;;
*)
    if ! "$REAL_DOCKER" "$@" </dev/null >"$FAULTS.met/said" 2>&1; then
        echo "$kind $at: the call itself failed" >>"$FAULTS.met/failed"
        cat "$FAULTS.met/said" >>"$FAULTS.met/failed"
    fi
    [ "$kind" != lose ] || exit 1
    ;;
esac
kill -KILL 0
"""


@dataclass(frozen=True)
class Fault:
    kind: str
    at: str
    script: str = ""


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
        self.tools = folder / "faulty"
        self.tools.mkdir()
        (self.tools / "docker").write_text(FAULTY_DOCKER)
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

    def faulted(self, *command: str, faults: tuple[Fault, ...]) -> subprocess.CompletedProcess[str]:
        """The script with each of `faults` met, in order, by its calls to Docker."""
        real = shutil.which("docker")
        assert real is not None
        planned, met = self.tools / "faults", self.tools / "faults.met"
        for folder in (planned, met):
            shutil.rmtree(folder, ignore_errors=True)
            folder.mkdir()
        for n, fault in enumerate(faults):
            (planned / str(n)).write_text(f"{fault.kind}\n{fault.at}\n{fault.script}\n")
        ran = subprocess.run(
            ["sh", str(self.folder / "mendari-site"), *command],
            env={
                **self.environment,
                "PATH": f"{self.tools}{os.pathsep}{os.environ['PATH']}",
                "REAL_DOCKER": real,
                "FAULTS": str(planned),
            },
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=900,
            check=False,
            start_new_session=True,
        )
        said = (faults, ran.stdout[-3000:], ran.stderr[-3000:])
        assert not list(planned.iterdir()), ("never met", *said)
        failed = met / "failed"
        assert not failed.exists(), (failed.read_text(), *said)
        return ran

    def cut(self, when: str, at: str, *command: str) -> None:
        """The script killed `when` (before or after) it calls Docker with `at`."""
        ran = self.faulted(*command, faults=(Fault(f"kill-{when}", at),))
        assert ran.returncode == -signal.SIGKILL, (when, at, ran.stdout[-3000:], ran.stderr[-3000:])

    def failed(self, *command: str, faults: tuple[Fault, ...]) -> str:
        """What the script says on its way out, its call to Docker having failed as planned."""
        ran = self.faulted(*command, faults=faults)
        assert ran.returncode == 1, (faults, ran.stdout[-4000:], ran.stderr[-4000:])
        return ran.stderr

    def sql(self, statement: str) -> str:
        return self.psql(statement).stdout.strip()

    def psql(self, statement: str) -> subprocess.CompletedProcess[str]:
        command = ("exec", self.database, "psql", "-XAtq", "-U", "mendari")
        return self.docker(*command, "-d", "mendari", "-v", "ON_ERROR_STOP=1", "-c", statement)

    def client(self) -> str:
        """A planned script: another client connects and stays, and the script ends only once the
        database shows it."""
        psql = "psql -XAtq -U mendari -d mendari -c"
        return (
            f"docker exec -d -e PGAPPNAME={CLIENT} {self.database} {psql} 'SELECT pg_sleep(900)'\n"
            "for _ in 1 2 3 4 5 6 7 8 9 10 11 12 13 14 15 16 17 18 19 20; do\n"
            f'    [ "$(docker exec {self.database} {psql} "{CONNECTED}")" != 1 ] || exit 0\n'
            "    sleep 1\ndone\nexit 1"
        )

    def disconnect(self) -> None:
        """That client is ended, and gone before anything is asked again."""
        ended = "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE application_name = "
        assert self.sql(f"{ended}'{CLIENT}'") == "t"
        for _ in range(20):
            if self.sql(CONNECTED) == "0":
                return
            time.sleep(0.5)
        raise AssertionError("the client is still connected")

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


# -- across the mark ------------------------------------------------------------------------------

BEFORE = int(LATEST.mark.split("/")[1])
UPGRADE = ("upgrade", "--image")
RESUME = ("upgrade", "--resume")
LONG_RUNNING = ["engine", "jobs", "postgres", "proxy"]
# The calls the script makes to Docker, by words only that step's hold.
STOP = "stop proxy jobs engine"
TRAIL = "mendari audit verify --db"
BACKUP = "jobs upgrade-backup"
PREPARE = "/site/upgrade.py prepare"
RENEW = "/site/upgrade.py renew"
MIGRATE = "-T migrate"
IDLE = "jobs check-stopped"
SWITCH = "mendari.install image --dir"
FINISH = "/site/upgrade.py finish"
START = "up -d --remove-orphans"
PROBE = "/site-upgrade.py probe"


def at_the_old_mark(site: Rehearsal, pending: bool) -> None:
    """Nothing was migrated or switched, whatever else the interruption left."""
    assert site.marks()[0] == LATEST.mark and site.recorded() == RELEASED
    assert site.pending() is pending


def stopped(site: Rehearsal) -> None:
    assert site.running() == ["postgres"] and not site.serves()


def dumped(site: Rehearsal, backup: str, table: str) -> str:
    """The rows of `table` in a dump in backups/, as text."""
    ran = site.docker(
        *("run", "--rm", "--network", "none", "-v", f"{site.folder}/backups:/backups:ro"),
        *("--entrypoint", "pg_restore", site.postgres_image()),
        *("--data-only", "-t", table, "-f", "-", f"/backups/{backup}"),
    )
    assert ran.returncode == 0, ran.stderr
    return ran.stdout


def scanned(site: Rehearsal, *, new: int) -> dict[str, Any]:
    """The scan the upgrade guide gives, run with the release that migrated: every decision from
    before the mark is accepted, and each one since is replayed from its own record."""
    ran = site.in_engine('mendari audit replay --db "$DATABASE_URL" --all-orgs --accept-legacy')
    assert ran.returncode == 0, ran.stdout[-3000:] + ran.stderr[-3000:]
    summary: dict[str, Any] = json.loads(ran.stdout.splitlines()[-1])
    counts = summary["counts"]
    assert set(counts) <= {"legacy", "same", "no_policy"}, summary
    assert counts.get("same", 0) + counts.get("no_policy", 0) == new, summary
    assert summary["rows"] == summary["authenticated"] == counts["legacy"] + new, summary
    return summary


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


def test_each_refusal_and_lost_reply_across_the_mark_leaves_one_way_on(
    site: Rehearsal, candidate: str
) -> None:
    """Section 6's table, a row at a time, on one install that goes on from each."""
    operator = site.installed(RELEASED)
    site.done("hold", "a rehearsal")
    (hold,) = [each["id"] for each in held(site)]
    work = write(operator, "before")
    upgrade = (*UPGRADE, candidate)
    rows: list[str] = []

    def refused(row: str, *faults: Fault, command: tuple[str, ...] = upgrade) -> str:
        rows.append(row)
        return site.failed(*command, faults=faults)

    def serves_as_before() -> None:
        at_the_old_mark(site, pending=False)
        site.serves_on(RELEASED)
        persists(site, operator, hold, work)

    # The stop is refused: what ran still runs. Then it is done and its reply lost.
    told = refused("stop refused", Fault("refuse", STOP))
    assert "Check each writer, then run the upgrade again" in told and "--resume" not in told
    serves_as_before()
    told = refused("stop lost", Fault("lose", STOP))
    assert "Check each writer, then run the upgrade again" in told
    at_the_old_mark(site, pending=False)
    stopped(site)

    # The stopped trail does not verify: an event changed as the engine stopped.
    changed = "UPDATE audit_events SET event = {} WHERE seq = (SELECT min(seq) FROM audit_events)"
    original = site.sql("SELECT event FROM audit_events ORDER BY seq LIMIT 1")
    tamper = (
        f'docker exec {site.database} psql -Xq -v ON_ERROR_STOP=1 -U mendari -d mendari -c "'
        + changed.format("'tampered.with'")
        + '"'
    )
    told = refused("stopped trail", Fault("then", STOP, tamper))
    assert "does not verify with every writer stopped" in told and '"ok": false' in told
    assert "incident-runbook.md" in told and "./mendari-site start" in told
    assert "--resume" not in told
    at_the_old_mark(site, pending=False)
    stopped(site)
    site.sql(changed.format(f"'{original}'"))
    site.done("start")
    serves_as_before()

    # The check itself fails, then the backup: the old version starts again by itself.
    for row, *faults in (
        ("check failed", Fault("then", STOP, ":"), Fault("refuse", TRAIL)),
        ("backup failed", Fault("refuse", BACKUP)),
    ):
        assert f"{RELEASED} serves again" in refused(row, *faults)
        serves_as_before()
    # And where its marks cannot be confirmed it does not.
    told = refused("marks unconfirmed", Fault("refuse", BACKUP), Fault("refuse", PROBE))
    assert "Nothing was switched" in told
    at_the_old_mark(site, pending=False)
    stopped(site)

    # The dump is made and its record is not, then is and its reply is lost: pending.
    made = len(site.backups())
    told = refused("intent refused", Fault("refuse", PREPARE))
    assert "If pending, run ./mendari-site upgrade --resume" in told
    at_the_old_mark(site, pending=False)
    assert "there is no unfinished upgrade" in site.refused(*RESUME)
    refused("intent lost", Fault("lose", PREPARE))
    at_the_old_mark(site, pending=True)
    stopped(site)
    assert len(site.backups()) == made + 2
    first = site.note()["backup"]

    # A client connects after the resume's own dump, and is refused until it is gone.
    connects = Fault("then", BACKUP, site.client())
    told = refused("client after the dump", connects, command=RESUME)
    assert "takes a new backup" in told and "upgrade --resume" in told
    at_the_old_mark(site, pending=True)
    second = site.note()["backup"]
    assert second != first and first in site.backups()
    for command in ((*RESUME, "--check"), RESUME):
        assert "takes a new backup" in site.refused(*command)
        at_the_old_mark(site, pending=True)
    assert site.note()["backup"] == second
    site.disconnect()

    # The migration is refused, and the store stays at the old mark: the stale backup. The old
    # engine is started by hand, which reads no pending record, and decides.
    told = refused("migration refused", Fault("refuse", MIGRATE), command=RESUME)
    assert "--resume" in told
    at_the_old_mark(site, pending=True)
    stale = site.note()["backup"]
    assert stale not in (first, second)
    site.compose("up", "-d")
    site.compose("up", "-d", "--wait", "engine", "proxy")
    late = write(operator, "late")
    for command in ((*RESUME, "--check"), RESUME):
        told = site.refused(*command)
        assert "has not stopped" in told and "takes a new backup" in told
        assert site.running() == LONG_RUNNING and site.serves()
        assert site.note()["backup"] == stale
    for other in (("start",), ("rollback",), ("restore", f"backups/{stale}", "--yes")):
        assert "an upgrade is unfinished" in site.refused(*other), other
    site.compose("stop", "proxy", "jobs", "engine")

    # It has exited, and no check can see what it wrote: the resume takes another backup. This
    # time the migration commits and its reply is lost, and the backup stays the upgrade's.
    old_events = int(site.sql(f"{LISTED} audit_events"))
    told = refused("migration lost", Fault("lose", MIGRATE), command=RESUME)
    assert "may have committed" in told and "--resume" in told
    kept = site.note()["backup"]
    assert kept != stale and {first, second, stale, kept} <= set(site.backups())
    assert site.marks()[0] == audit.ENGINE_SCHEMA.mark and site.pending()
    assert site.recorded() == RELEASED
    assert all(decision in dumped(site, kept, "decisions") for decision in late.ids)
    assert not any(decision in dumped(site, stale, "decisions") for decision in late.ids)
    site.done(*RESUME, "--check")
    assert site.pending() and site.recorded() == RELEASED

    # The image is not recorded.
    refused("image not recorded", Fault("refuse", SWITCH), command=RESUME)
    assert site.recorded() == RELEASED and site.pending()

    # It is, and the marks and the clients are asked for once more: a mark that moved meanwhile,
    # then a client since the check before the migration. Nothing starts, and the backup stays.
    def switched() -> None:
        assert site.recorded() == candidate and site.pending()
        assert site.note()["backup"] == kept
        stopped(site)

    mark = "UPDATE settings SET value = 'mendari-engine/{}' WHERE name = 'schema'"
    moved = (
        f"docker exec {site.database} psql -Xq -v ON_ERROR_STOP=1 -U mendari -d mendari "
        f'-c "{mark.format(WRITES + 1)}"'
    )
    told = refused("mark after the image", Fault("then", SWITCH, moved), command=RESUME)
    assert "the database changed during the image switch" in told and "--resume" in told
    switched()
    site.sql(mark.format(WRITES))
    later = (Fault("then", IDLE, ":"), Fault("then", IDLE, site.client()))
    told = refused("client after the migration", *later, command=RESUME)
    assert "Stop any other client, then run ./mendari-site upgrade --resume" in told
    switched()
    told = site.refused(*RESUME)
    assert f"backups/{kept} stays this upgrade's backup" in told and "new backup" not in told
    switched()
    site.disconnect()

    # The upgrade is not finished, then it is and the reply is lost.
    refused("finish refused", Fault("refuse", FINISH), command=RESUME)
    assert site.recorded() == candidate and site.pending()
    assert "an upgrade is unfinished" in site.refused("start")
    told = refused("finish lost", Fault("lose", FINISH), command=RESUME)
    assert f"confirm .env names {candidate} before ./mendari-site start" in told
    assert site.recorded() == candidate and not site.pending()
    assert site.note()["backup"] == kept
    stopped(site)
    site.done("start")
    site.serves_on(candidate)
    persists(site, operator, hold, work, late)
    after = write(operator, "after")
    newer = persists(site, operator, hold, work, late, after)
    assert fenced(site) == old_events
    report(
        f"{LATEST.version} to the candidate, refused at each step",
        source=RELEASED,
        target=candidate,
        marks=[LATEST.mark, audit.ENGINE_SCHEMA.mark],
        refusals=rows,
        backups=len(site.backups()),
        scan=scanned(site, new=len(after.ids)),
        events=newer["events"],
    )


def test_an_upgrade_across_the_mark_cut_at_each_durable_step_finishes_when_run_again(
    site: Rehearsal, candidate: str
) -> None:
    operator = site.installed(RELEASED)
    site.done("hold", "a rehearsal")
    (hold,) = [each["id"] for each in held(site)]
    work = write(operator, "before")
    upgrade = (*UPGRADE, candidate)
    cuts: list[str] = []

    def cut(when: str, step: str, *command: str) -> None:
        site.cut(when, step, *command)
        cuts.append(f"{when} {step}")

    # Nothing is pending until the record is made: the same command again, or `start`.
    cut("before", STOP, *upgrade)
    at_the_old_mark(site, pending=False)
    site.serves_on(RELEASED)
    persists(site, operator, hold, work)
    for when, step in (("after", STOP), ("before", BACKUP), ("after", BACKUP)):
        made = len(site.backups())
        cut(when, step, *upgrade)
        at_the_old_mark(site, pending=False)
        stopped(site)
        assert len(site.backups()) == made + ((when, step) == ("after", BACKUP))
    site.done("start")
    site.serves_on(RELEASED)
    persists(site, operator, hold, work)

    # Pending from here: at the old mark each resume takes a new backup, wherever it is cut.
    cut("after", PREPARE, *upgrade)
    noted = [site.note()["backup"]]
    for when, step in (("before", RENEW), ("after", RENEW), ("before", MIGRATE)):
        at_the_old_mark(site, pending=True)
        stopped(site)
        assert "an upgrade is unfinished" in site.refused("start")
        cut(when, step, *RESUME)
        noted.append(site.note()["backup"])
    assert noted[0] == noted[1] and len(set(noted)) == 3 and set(noted) <= set(site.backups())
    at_the_old_mark(site, pending=True)

    # At the new mark it keeps the one it has.
    cut("after", MIGRATE, *RESUME)
    kept = site.note()["backup"]
    assert kept not in noted and site.marks()[0] == audit.ENGINE_SCHEMA.mark
    for when, step, recorded, pending in (
        ("before", SWITCH, RELEASED, True),
        ("after", SWITCH, candidate, True),
        ("before", FINISH, candidate, True),
        ("after", FINISH, candidate, False),
    ):
        cut(when, step, *RESUME)
        assert (site.recorded(), site.pending()) == (recorded, pending), (when, step)
        assert site.note()["backup"] == kept
        stopped(site)
    # Recorded and finished, and not started: the same command starts it, cut again as it does.
    cut("after", START, *upgrade)
    told = site.done(*upgrade)
    assert f"Already on {candidate}" in told
    site.serves_on(candidate)
    assert "Nothing to do" in site.done(*upgrade)
    after = write(operator, "after")
    verified = persists(site, operator, hold, work, after)
    assert fenced(site) > 0
    report(
        f"{LATEST.version} to the candidate, cut",
        source=RELEASED,
        target=candidate,
        marks=[LATEST.mark, audit.ENGINE_SCHEMA.mark],
        cuts=cuts,
        scan=scanned(site, new=len(after.ids)),
        events=verified["events"],
    )


# -- back by a restore, with an erasure made since ------------------------------------------------

NOTE = "Synthetic reviewer's note, to be erased"
ERASED_BY = "dpo@stmarys.example"


def printed(told: str, database: str) -> list[str]:
    """The commands a restore prints to list what was done after its backup."""
    return [
        line.strip()
        for line in told.splitlines()
        if line.strip().startswith("MENDARI_IMAGE=") and database in line
    ]


def test_a_return_is_a_restore_after_which_each_erasure_is_found_and_made_again(
    site: Rehearsal, candidate: str
) -> None:
    operator = site.installed(RELEASED)
    site.done("hold", "a rehearsal")
    (hold,) = [each["id"] for each in held(site)]
    work = write(operator, "before")
    with_input = work.waiting[0]
    noted = decide(operator, {"message": {"body": "Can I get a refill? (noted)"}}).json()["id"]
    reviewed = operator.post(
        f"/api/review/{noted}",
        json={
            "final_label": "refill",
            "reviewer": ADA[2],
            "note": NOTE,
            "texts": {"acknowledgement": "withhold"},
        },
    )
    assert reviewed.status_code == 200, reviewed.text

    def note_of() -> dict[str, Any]:
        events = operator.get(f"/api/audit/{noted}").json()["events"]
        (event,) = [each for each in events if each["event"] == "review.resolved"]
        found: dict[str, Any] = event
        return found

    def input_kept() -> bool:
        answer = operator.get(f"/api/audit/{with_input}")
        assert answer.status_code == 200, answer.text
        return bool((answer.json().get("record") or {}).get("input"))

    def note_erased() -> bool:
        found = note_of()
        return found["note"] is None and found["note_status"] == "erased"

    note_id = note_of()["payload"]["note_ref"]["id"]
    assert input_kept() and note_of()["note"] == NOTE

    # The new version is refused its start, and the upgrade is done: `start` finishes it.
    with watched(site) as forward:
        told = site.failed(*UPGRADE, candidate, faults=(Fault("refuse", START),))
        assert "The database is migrated and .env names the new version" in told
        backup = site.note()["backup"]
        assert f"./mendari-site rollback --restore backups/{backup}" in told
        assert site.recorded() == candidate and not site.pending()
        site.done("start")
        site.serves_on(candidate)
    after = write(operator, "after")
    persists(site, operator, hold, work, after)

    # Erased with the new version: an input and a note the backup holds.
    def erase(reason: str = "request") -> None:
        by = f'--reason {reason} --by {ERASED_BY} --db "$DATABASE_URL"'
        for what in (f"phi erase --decision {with_input}", f"notes erase --id {note_id}"):
            erased = site.in_engine(f"mendari {what} {by}")
            assert erased.returncode == 0, erased.stdout + erased.stderr

    erase()
    assert not input_kept() and note_erased()

    # A plain rollback, and one that names another backup, change nothing.
    everywhere = everything(site)
    daily = next(name for name in site.backups() if name != backup)
    told = site.refused("rollback")
    assert "Restoring the pre-upgrade backup drops subsequent work" in told
    assert f"rollback --restore backups/{backup}" in told and "Nothing was changed" in told
    told = site.refused("rollback", "--restore", f"backups/{daily}", "--yes")
    assert f"requires the upgrade's own backup, backups/{backup}" in told
    assert "not rolled back" in site.refused("rollback", "--restore", f"backups/{backup}")
    assert everything(site) == everywhere
    site.serves_on(candidate)

    with watched(site) as back:
        told = site.done("rollback", "--restore", f"backups/{backup}", answer="restore\n")
    site.serves_on(RELEASED)
    assert site.marks()[0] == LATEST.mark and "Everyone was signed out" in told
    (kept,) = [name for name in site.databases() if name.startswith("mendari_before_")]
    assert f"./mendari-site forget {kept}" in told
    assert f"backups/{backup} still holds what was erased" in told and "No age expires it" in told
    # The later work is gone and what was erased is back, held.
    operator = site.sign_in(ADA)
    operator.post("/api/notice/acknowledge")
    for decision in after.ids:
        assert operator.get(f"/api/audit/{decision}").status_code == 404
    reasons = {each["reason"]: each["id"] for each in held(site)}
    assert "restored from a backup" in reasons and hold in reasons.values()
    persists(site, operator, hold, work)
    assert input_kept() and note_of()["note"] == NOTE

    # The printed commands, exactly as printed, name both erasures. The old version cannot.
    commands = printed(told, kept)
    assert len(commands) == 2 and all(candidate in each for each in commands)
    listed = ""
    for command in commands:
        ran = subprocess.run(
            ["sh", "-c", command],
            cwd=site.folder,
            env=site.environment,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        assert ran.returncode == 0, ran.stdout[-2000:] + ran.stderr[-2000:]
        listed += ran.stdout
        older = subprocess.run(
            ["sh", "-c", command.replace(candidate, RELEASED)],
            cwd=site.folder,
            env=site.environment,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=300,
            check=False,
        )
        assert older.returncode != 0 and "newer Mendari" in older.stderr, older.stderr
    for event, named in (("input.erased", with_input), ("note.erased", note_id)):
        (line,) = [each for each in listed.splitlines() if event in each and named in each]
        assert ERASED_BY in line

    # Made again on the restored database, whose trail and notes verify.
    erase()
    assert not input_kept() and note_erased()
    checked = site.in_engine('mendari audit verify --notes --db "$DATABASE_URL"')
    assert checked.returncode == 0, checked.stdout + checked.stderr
    verified = persists(site, operator, hold, work)

    # The kept database goes when it is forgotten. The upgrade's own backup holds both still, and
    # no age expires it: the jobs keep it until another upgrade's stopped backup takes its place.
    site.done("forget", kept)
    assert kept not in site.databases()
    assert with_input in dumped(site, backup, "decision_inputs")
    assert note_id in dumped(site, backup, "notes")
    aged = time.time() - 60 * 24 * 3600
    for name in site.backups():
        os.utime(site.folder / "backups" / name, (aged, aged))
    site.done("backup")
    assert backup in site.backups() and daily not in site.backups()

    # Forward again is an upgrade, with a stopped backup of its own, and the erasures stay made.
    told = site.done("rollback")
    assert "requires the upgrade procedure" in told and "It migrated the database" in told
    site.serves_on(candidate)
    newer = site.note()["backup"]
    assert newer != backup
    assert with_input not in dumped(site, newer, "decision_inputs")
    site.done("backup")
    assert backup not in site.backups() and newer in site.backups()
    assert not input_kept() and note_erased()
    last = persists(site, operator, hold, work)
    report(
        f"the candidate back to {LATEST.version} by a restore, and forward again",
        source=candidate,
        target=RELEASED,
        marks=[audit.ENGINE_SCHEMA.mark, LATEST.mark],
        outage_s=[round(forward.seconds, 1), round(back.seconds, 1)],
        refusals=["a plain rollback", "another backup", "no confirmation"],
        erased_again=["input.erased", "note.erased"],
        events=[verified["events"], last["events"]],
    )


# -- forward repair, beside a registry that signed ------------------------------------------------


def test_a_signed_registry_is_never_restored_over_and_a_second_build_repairs_forward(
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
    registry = LATEST_REGISTRY_MARK
    assert site.marks() == (LATEST.mark, registry)

    told = site.done(*UPGRADE, candidate)
    assert "requires forward repair. Never restore over it" in told
    assert site.marks() == (audit.ENGINE_SCHEMA.mark, registry)
    site.serves_on(candidate)
    after = write(operator, "after")
    persists(site, operator, hold, work, after)

    backup = site.note()["backup"]
    everywhere = everything(site)
    for command in (
        ("rollback",),
        ("rollback", "--restore", f"backups/{backup}", "--yes"),
        ("restore", f"backups/{backup}", "--yes"),
    ):
        told = site.refused(*command)
        assert "the registry log has signed" in told and "repair forward" in told, command
        assert everything(site) == everywhere, command

    # A second build of the new mark takes the first one's place, and every decision stays.
    with built(f"mendari-engine:repair-{os.getpid()}", newer_source(tmp_path)) as repaired:
        with watched(site) as outage:
            told = site.done(*UPGRADE, repaired)
        assert "Nothing needed migrating" in told and "Stopping the version running" not in told
        site.serves_on(repaired)
        assert site.marks() == (audit.ENGINE_SCHEMA.mark, registry)
        resumed = write(operator, "repaired")
        last = persists(site, operator, hold, work, after, resumed)
        assert site.sql("SELECT note FROM hub_log_heads ORDER BY size, time").startswith(heads)
        report(
            "a second build of the new mark in place of the first",
            source=candidate,
            target=repaired,
            marks=[audit.ENGINE_SCHEMA.mark, registry],
            outage_s=round(outage.seconds, 1),
            refusals=["rollback", "rollback --restore", "restore"],
            scan=scanned(site, new=len(after.ids) + len(resumed.ids)),
            events=last["events"],
        )
        # While the second build's name is still there: nothing of it outlives the site.
        site.remove()
