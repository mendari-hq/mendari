# SPDX-License-Identifier: Apache-2.0
"""A site's continuous archive and the recovery from it, run for real with Docker (`deploy/site`,
`archive.sh` and `mendari-site recover`), on this tree's own image:

    MENDARI_SITE_E2E=1 uv run pytest tests/test_recovery_drill.py -n0 -p no:cacheprovider

Skipped unless asked for: it builds the engine's image and takes tens of minutes. The drill itself
(five losses of the database under load, over an hour) is asked for apart, with MENDARI_DRILL=1;
MENDARI_DRILL_FOLDER=<folder> keeps its report, its witness, the judge's words and the log.
MENDARI_DRILL_IMAGE=<tag>@sha256:<digest> runs an image built already.

The drill is `local`: one machine, whose archive is on the disk of its database. Its controller,
witness and judge are outside the install, and none of them is the custodian a live drill needs.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from scripts import check_recovery_report as judge

from mendari import __version__
from tests.conftest import ROOT
from tests.support import recovery_world
from tests.support.recovery_world import ArchivedSite, Drill, until
from tests.test_site_e2e import head
from tests.test_upgrade_rehearsal import (
    candidate,  # noqa: F401  (a fixture)
    held,
    write,
)

pytestmark = [
    pytest.mark.skipif(
        os.environ.get("MENDARI_SITE_E2E") != "1",
        reason="runs the one-machine install with Docker: set MENDARI_SITE_E2E=1 to run it",
    ),
    pytest.mark.skipif(shutil.which("docker") is None, reason="Docker is not installed"),
]


@pytest.fixture(scope="module")
def image(request: pytest.FixtureRequest) -> str:
    given = os.environ.get("MENDARI_DRILL_IMAGE")
    return given or str(request.getfixturevalue("candidate"))


@pytest.fixture
def site(tmp_path: Path) -> Iterator[ArchivedSite]:
    made = ArchivedSite(tmp_path)
    try:
        yield made
    finally:
        made.remove()


def utc(at: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(at))


def holds_work(site: ArchivedSite, there: list[str], gone: list[str]) -> None:
    """The site serves what it did before the cut and nothing after it, whole and held."""
    operator = site.operator()
    answers = [operator.get(f"/api/audit/{each}").status_code for each in (*there, *gone)]
    assert answers == [200] * len(there) + [404] * len(gone)
    assert head(site.done("verify"))["ok"] is True
    assert "restored from a backup" in [hold["reason"] for hold in held(site)]
    assert not site.recovering() and "Readiness: ready" in site.done("status")


def logged(site: ArchivedSite, service: str) -> str:
    told = site.docker("logs", f"{site.project}-{service}-1")
    return told.stdout + told.stderr


def break_the_log(site: ArchivedSite) -> None:
    """The database goes on without an archive that stopped, past the log it keeps for one."""
    assert site.docker("stop", f"{site.project}-archive-1").returncode == 0
    site.sql("ALTER SYSTEM SET max_slot_wal_keep_size = '16MB'")
    site.sql("SELECT pg_reload_conf()")
    for _ in range(6):
        site.sql("CREATE TEMP TABLE filler (n integer)")
        site.sql("SELECT pg_switch_wal()")
    site.sql("CHECKPOINT")
    assert site.sql("SELECT wal_status FROM pg_replication_slots") == "lost"


def test_the_archive_goes_on_by_itself_and_says_when_it_does_not(
    site: ArchivedSite, image: str
) -> None:
    site.installed(image)
    assert "Continuous archive: off" in site.done("status")  # nothing new by default
    told = site.archive_on("--max-gb", "1")
    assert "The continuous archive is on" in told
    assert site.store.stat().st_mode & 0o777 == 0o700
    site.archived()
    span, archiver = site.span(), f"{site.project}-archive-1"

    # The database restarted, then the archiver killed: the same unbroken span goes on.
    site.docker("restart", f"{site.project}-postgres-1")
    site.archived(120)
    site.docker("kill", archiver)
    site.docker("start", archiver)
    site.archived(120)
    assert site.span() == span and not site.problem()

    # The disk is not there: said each minute, never waited for, and nothing written beside it.
    (site.store / "ARCHIVE").rename(site.store / "away")
    said = site.folder / "backups" / ".archive-status"
    until(lambda: said.exists() and said.read_text().strip() == "failed", 200, "the jobs say it")
    assert "is its disk mounted?" in site.problem() and site.serves()
    assert "THE CONTINUOUS ARCHIVE IS NOT WHOLE" in logged(site, "jobs")
    assert "NOT WHOLE" in site.done("archive")
    (site.store / "away").rename(site.store / "ARCHIVE")
    site.archived(180)
    assert site.span() == span  # the database kept the log for it
    until(lambda: said.read_text().strip() == "ok", 90, "the jobs say it is put right")

    site.docker("rm", "-f", archiver)
    site.disk.rename(site.folder / "unplugged")
    started = site.run("start")
    assert started.returncode == 0 and "THE CONTINUOUS ARCHIVE DID NOT START" in started.stderr
    assert site.serves() and not site.disk.exists()  # never made in the disk's place
    (site.folder / "unplugged").rename(site.disk)
    site.done("start")
    site.archived(120)

    # A break of the log: another span, no time inside the break restored, and the daily run says
    # it and fails by it even though the archive is whole again by then.
    break_the_log(site)
    broke = time.time()
    time.sleep(2)
    site.docker("start", archiver)
    until(lambda: site.span() != span and site.proved() > broke + 3, 180, "another span")
    refused = site.refused("recover", "--to", utc(broke + 1), "--yes")
    assert "cannot be restored to" in refused and "Nothing was changed" in refused
    until(lambda: "HAS A GAP after" in logged(site, "jobs"), 90, "the jobs say it")
    daily = site.docker("exec", f"{site.project}-jobs-1", "sh", "/jobs.sh", "once")
    assert daily.returncode == 1 and "HAS A GAP after" in daily.stdout + daily.stderr
    assert not (site.folder / "backups" / ".archive-gap").exists()

    # Bounded by age and by size, and never without a base to go back to.
    old = int(time.time()) - 15 * 86400
    position = (span / "proved").read_text().split()[1]
    (span / "proved").write_text(f"{old} {position}\n")
    current = site.span()
    site.docker("restart", archiver)
    until(lambda: not span.exists(), 60, "what is past its days dropped")
    assert site.span() == current
    site.sql("ALTER SYSTEM SET max_slot_wal_keep_size = '4GB'")
    site.sql("SELECT pg_reload_conf()")
    for _ in range(72):
        site.sql("CREATE TEMP TABLE filler (n integer)")
        site.sql("SELECT pg_switch_wal()")
    site.archived(180)

    def megabytes() -> int:
        shown = subprocess.run(["du", "-sm", str(site.store)], capture_output=True, text=True)
        return int(shown.stdout.split()[0])

    assert megabytes() > 1024
    site.docker("restart", archiver)
    until(lambda: megabytes() < 1024, 240, "the archive back under its size")
    site.archived(120)
    assert len(list((site.span() / "base").glob("[0-9]*"))) == 1

    site.done("archive", "off")
    assert site.sql("SELECT count(*) FROM pg_replication_slots") == "0"
    assert site.sql("SELECT count(*) FROM pg_roles WHERE rolname = 'mendari_archive'") == "0"
    assert "SITE_ARCHIVE" not in site.settings() and site.serves()
    assert list(site.store.glob("gen-*"))  # what it wrote is the operator's to delete


def test_a_database_is_recovered_to_a_time_and_after_it_is_lost(
    site: ArchivedSite, image: str
) -> None:
    operator = site.installed(image)
    site.archive_on()
    early = write(operator, "early")
    time.sleep(2)
    between = time.time()
    time.sleep(2)
    late = write(operator, "late")
    site.archived()

    # A log that ends before what the archive proved, and a base that is not as it was taken.
    (newest,) = site.span().glob("wal/*.partial")
    away = newest.rename(site.disk / "away")
    damaged = site.refused("recover", "--yes")
    away.rename(newest)
    assert "the archive is damaged: its log ends before" in damaged
    (version,) = site.span().glob("base/[0-9]*/PG_VERSION")
    taken = version.read_bytes()
    version.write_bytes(taken + b" ")
    damaged = site.refused("recover", "--yes")
    version.write_bytes(taken)
    assert "is damaged: name a time before it" in damaged
    assert site.serves() and not site.recovering()

    # To a time, over the database still there. It is kept beside, and its password is another.
    before = site.password()
    told = site.done("recover", "--to", utc(between), "--yes")
    assert "kept as mendari_before_" in told and "outstanding: " in told
    holds_work(site, early.ids, late.ids)
    assert not site.opens_with(before) and site.opens_with(site.password())

    # Lost. No command puts an empty database in its place; `recover` brings it back.
    operator = site.operator()
    last = write(operator, "last")
    site.archived(180)
    site.lose_database()
    for command in ("start", "backup", "holds"):
        assert "an empty one would take its place" in site.refused(command)
    before = site.password()
    site.done("recover", "--yes")
    holds_work(site, [*early.ids, *last.ids], late.ids)
    assert not site.opens_with(before) and site.opens_with(site.password())
    site.archived(180)  # and the new database is archived, in a span of its own
    assert len(list(site.store.glob("gen-*"))) == 2

    # An engine left somewhere with the settings of before: refused by the database itself.
    def writes(reason: str, password: str) -> subprocess.CompletedProcess[str]:
        url = f"DATABASE_URL=postgresql://mendari:{password}@postgres:5432/mendari"
        network = ("--network", f"{site.project}_default")
        hold = ("mendari", "automation", "hold", "--all-orgs", "--reason", reason)
        return site.docker(
            "run", "--rm", "--memory", "512m", *network, "-e", url, image.split("@")[0], *hold
        )

    stray = writes("stray", before)
    assert stray.returncode != 0 and "(OperationalError)" in stray.stderr
    assert writes("control", site.password()).returncode == 0  # so it was the password
    reasons = [hold["reason"] for hold in held(site)]
    assert "control" in reasons and "stray" not in reasons


# Each durable step of a recovery, cut before it or after it, in the order it makes them.
LOST = (
    ("after", " recover-begin "),
    ("after", "rm -s -f archive"),
    ("after", "up -d postgres"),
    ("before", " seed "),
    ("after", " seed "),
    ("after", " restore-into "),
    ("after", " prepare "),
    ("before", " swap "),
    ("after", " swap "),
    ("after", "log reopen"),
    ("after", "automation hold"),
    ("before", " recover-finish"),
    ("after", " recover-finish"),
)
LIVE = (
    ("after", " recover-begin "),
    ("before", "exec -T postgres psql"),  # the new password in .env alone
    ("after", " restore-into "),
    ("after", " swap "),
)


def test_a_recovery_cut_at_each_durable_step_ends_when_resumed(
    site: ArchivedSite, image: str
) -> None:
    operator = site.installed(image)
    site.archive_on()
    early = write(operator, "early")
    site.archived()
    for mode, cuts in (("lost", LOST), ("live", LIVE)):
        site.archived(180)  # past the first base of the span a recovery begins
        time.sleep(2)
        chosen = utc(time.time())
        time.sleep(2)
        late = write(site.operator(), mode)
        site.archived(180)
        if mode == "lost":
            site.lose_database()
        # Nothing durable yet: a replay cut short leaves the command to be given again.
        site.cut("after", " stage ", "recover", "--to", chosen, "--yes")
        assert not site.recovering()
        for when, at in cuts:
            begun = site.recovering()
            again = ("--resume",) if begun else ("--to", chosen, "--yes")
            site.cut(when, at, "recover", *again)
            if site.recovering():
                assert not site.serves()
                assert "recovery from the archive is unfinished" in site.refused("start")
        if site.recovering():
            site.done("recover", "--resume")
        else:
            site.done("start")  # cut after its end: verified and recorded, not started
        holds_work(site, early.ids, late.ids)


# What the drill cannot pass today, whoever runs it, and why (docs/engineering-standard.md, 9):
# exactly these, so that a probe that stops seeing what it checks fails here too.
KNOWN = {
    "manual: 1 manual steps",  # nothing at a site starts a recovery by itself
    "probe: release_refused failed",  # a hold stops automation, not what a person released
}
# And at a cut older than the protections: no independent record of them exists to apply again.
STALE_KNOWN = {
    "protection: 2 credentials missed",
    "protection: 2 erasures missed",
    "protection: 1 holds missed",
    "protection: 2 effects missed",
    "probe: start_replay_refused failed",
    "probe: revoked_access_refused failed",
}


@pytest.mark.skipif(
    os.environ.get("MENDARI_DRILL") != "1", reason="over an hour: set MENDARI_DRILL=1 to run it"
)
def test_the_drill_is_measured_and_judged_from_its_witness(
    site: ArchivedSite, image: str, tmp_path: Path
) -> None:
    folder = Path(os.environ.get("MENDARI_DRILL_FOLDER", tmp_path / "drill"))
    folder.mkdir(parents=True, exist_ok=True)
    site.installed(image)
    env = site.folder / ".env"
    env.write_text(site.settings() + "MENDARI_RATE_LIMITS=on,decide=1200/min:200\n")
    site.done("start")
    seeded = site.in_image(recovery_world.SEED, str(judge.EVENTS)).split()
    assert seeded == [str(judge.EVENTS), str(judge.ORGANIZATIONS)]
    site.archive_on()

    wheel = subprocess.run(
        ["uv", "build", "--wheel", "--out-dir", str(tmp_path / "wheel"), str(ROOT)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert wheel.returncode == 0, wheel.stderr[-2000:]
    (package,) = (tmp_path / "wheel").glob("*.whl")

    def git(*asked: str) -> str:
        told = subprocess.run(["git", *asked], capture_output=True, text=True, check=True, cwd=ROOT)
        return told.stdout.strip()

    tags = tuple(git("tag", "--points-at", "HEAD").split())
    expected = judge.Expected(
        profile="site",
        deployment=hashlib.sha256(site.project.encode()).hexdigest()[:32],
        release=recovery_world.drilled_release(__version__, tags, git("rev-parse", "HEAD")),
        package="sha256:" + hashlib.sha256(package.read_bytes()).hexdigest(),
        image=image.split("@")[1],
    )
    drill = Drill(site, folder / "drill.log")
    for kind in judge.KINDS:
        drill.trial(kind)
        # Kept after each: a drill that stops says what it had measured.
        witness = json.dumps(
            {
                "format": judge.WITNESS,
                "deployment": expected.deployment,
                "trials": drill.witness,
            }
        ).encode()
        report = drill.report(
            deployment=expected.deployment,
            release=expected.release,
            package=expected.package,
            image=expected.image,
        )
        report["evidence"]["witness"] = hashlib.sha256(witness).hexdigest()
        (folder / "witness.json").write_bytes(witness)
        (folder / "report.json").write_text(json.dumps(report, indent=1) + "\n")

    asked = [
        *("uv", "run", "python", "scripts/check_recovery_report.py", str(folder / "report.json")),
        *("--witness", str(folder / "witness.json"), "--profile", "site"),
        *("--deployment", expected.deployment, "--release", expected.release),
        *("--package", expected.package, "--image", expected.image),
    ]
    judged = subprocess.run(asked, capture_output=True, text=True, check=False, cwd=ROOT)
    (folder / "judged.txt").write_text(judged.stdout + judged.stderr)
    wrong, trials = judge.judge(
        (folder / "report.json").read_bytes(), (folder / "witness.json").read_bytes(), expected
    )
    assert wrong == [], judged.stdout
    for trial in trials:
        assert trial.invalid == [], judged.stdout
        known = KNOWN | STALE_KNOWN if trial.kind == "stale_cut" else KNOWN
        assert set(trial.failed) == known, judged.stdout
