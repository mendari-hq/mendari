# SPDX-License-Identifier: Apache-2.0
"""`scripts/bootstrap_scale.sh`, with every tool that would change a server replaced by one that
writes down how it was called. What the script refuses, it refuses before any of them."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tarfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/bootstrap_scale.sh"
WORKFLOW = ROOT / ".github/workflows/previous-suite.yml"
COMMIT = "a" * 40
RUNNING = '[ "$1" != is-active ] || [ -n "${ACTIVE:-}" ]\n'  # `systemctl is-active` otherwise fails
RECORDS = ("apt-get", "useradd", "swapoff", "systemctl", "chown", "journalctl", "docker")
# The runner's account has the system's own PATH: what it runs there is stood in for here.
ACCOUNT = r"""#!/bin/sh
[ "$1" = -u ] && [ "$2" = mendari-scale ] && [ "$3" = -- ] || exit 9
shift 3
echo "as-owner $*" >> "$CALLS"
while [ "$1" = env ] || [ "$1" = -i ] || [ "${1#*=}" != "$1" ]; do shift; done
case "$1 $*" in
  *rev-parse*) echo "$FOUND" ;;
  *postgres_image*) printf 'postgres@sha256:1\npooler@sha256:2\n' ;;
esac
"""
FETCH = r"""#!/bin/sh
echo "curl $*" >> "$CALLS"
while [ "$1" != -o ]; do shift; done
case "$2" in
  */sums) sum=$(sha256sum "$ARCHIVE") || exit 1
    echo "${sum%% *}  node-v24.24.0-linux-x64.tar.xz" > "$2" ;;
  *) cp "$SERVED" "$2" ;;
esac
"""


@pytest.fixture
def server(tmp_path: Path) -> dict[str, str]:
    """An environment in which this machine looks like a fresh server, and nothing is changed."""
    if not shutil.which("sha256sum"):
        pytest.skip("needs sha256sum")
    tools, base = tmp_path / "bin", tmp_path / "base"
    tools.mkdir()
    (tmp_path / "units").mkdir()
    tree = tmp_path / "node-v24.24.0-linux-x64/bin"
    tree.mkdir(parents=True)
    (tree / "node").write_text("node")
    node = tmp_path / "node.tar.xz"
    with tarfile.open(node, "w:xz") as archive:
        archive.add(tree.parent, tree.parent.name)
    scripts = {
        "uname": '#!/bin/sh\n[ "$1" = -s ] && echo Linux || echo x86_64\n',
        "id": '#!/bin/sh\n[ "$1" = -u ] && echo "${UID_SAID:-0}" || exit 1\n',
        "runuser": ACCOUNT,
        "curl": FETCH,
        **{name: f'#!/bin/sh\necho "{name} $*" >> "$CALLS"\n' for name in RECORDS},
    }
    # `docker cp` leaves uv where the script marks it executable.
    scripts["docker"] += '[ "$1" != cp ] || echo uv > "$3"\n'
    scripts["systemctl"] += RUNNING
    for name, text in scripts.items():
        (tools / name).write_text(text)
        (tools / name).chmod(0o755)
    checkout = base / "checkout"
    checkout.mkdir(parents=True)
    shutil.copyfile(ROOT / "Dockerfile", checkout / "Dockerfile")
    return {
        "PATH": f"{tools}{os.pathsep}{os.environ['PATH']}",
        "SCALE_BASE": str(base),
        "SCALE_UNITS": str(tmp_path / "units"),
        "SCALE_FSTAB": str(tmp_path / "fstab"),
        "CALLS": str(tmp_path / "calls"),
        "COPYFILE_DISABLE": "1",  # no `._` twins on a Mac
        "FOUND": COMMIT,
        "ARCHIVE": str(node),  # not NODE, which the script sets and so would hand on
        "SERVED": str(node),
    }


def run(*args: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sh", str(SCRIPT), *args], env=env, capture_output=True, text=True, timeout=60
    )


def calls(env: dict[str, str]) -> list[str]:
    path = Path(env["CALLS"])
    return path.read_text().splitlines() if path.exists() else []


def test_a_fresh_server_is_prepared_from_hashes_alone(server: dict[str, str]) -> None:
    done = run("prepare", COMMIT, env=server)
    assert done.returncode == 0, done.stderr
    assert f"ready: {COMMIT}" in done.stderr
    made = calls(server)
    fetched = next(c for c in made if " fetch " in c)
    assert fetched.endswith(f"--depth 1 https://github.com/mendari-hq/mendari.git {COMMIT}")
    pulled = [c.split()[-1] for c in made if c.startswith("docker pull")]
    pin = re.search(r"^FROM (\S+) AS uv$", (ROOT / "Dockerfile").read_text(), re.M)
    assert pin and pulled == [pin[1], "postgres@sha256:1", "pooler@sha256:2"]
    assert all("@sha256:" in image for image in pulled)
    tools = Path(server["SCALE_BASE"]) / "tools"
    assert os.access(tools / "uv", os.X_OK) and (tools / "node/bin/node").read_text() == "node"
    assert next(c for c in made if "uv sync" in c).count("--frozen") == 1
    # Nothing of the caller's environment reaches the runner's account.
    assert all("env -i HOME=" in c for c in made if c.startswith("as-owner"))


def test_neither_swap_nor_an_upgrade_comes_back_with_a_reboot(server: dict[str, str]) -> None:
    """The run goes on by itself after one, in the middle of its measurements."""
    disk = "UUID=1 / ext4 defaults 0 1\n"
    note = "# a swap file: /old none swap sw 0 0\n"
    table = Path(server["SCALE_FSTAB"])
    table.write_text(f"{disk}{note}/swapfile none swap sw 0 0\nUUID=2\tnone\tswap\tsw\t0\t0\n")
    for _ in range(2):  # prepared again, it says the same
        assert run("prepare", COMMIT, env=server).returncode == 0
        assert table.read_text() == (
            f"{disk}{note}# /swapfile none swap sw 0 0\n# UUID=2\tnone\tswap\tsw\t0\t0\n"
        )
    assert [path.name for path in table.parent.glob("fstab*")] == ["fstab"]
    made = calls(server)
    assert "swapoff -a" in made
    masked = next(c for c in made if c.startswith("systemctl mask ")).split()[2:]
    assert {"apt-daily.timer", "apt-daily-upgrade.timer", "unattended-upgrades.service"} < {*masked}
    assert "swap.target" in masked
    assert not any(c.startswith("systemctl unmask") for c in made)


@pytest.mark.parametrize(
    ("args", "change", "said"),
    [
        (("prepare", "main"), {}, "whole hash"),
        (("prepare", COMMIT[:12]), {}, "whole hash"),
        (("prepare", COMMIT), {"UID_SAID": "501"}, "as root"),
        (("start", "a b.json"), {}, "profile's path"),
        (("start", "tests/none.json"), {}, "no such profile"),
        (("collect",), {}, "no report yet"),
        ((), {}, "prepare COMMIT"),
        (("prepare",), {}, "prepare COMMIT"),
        (("status", "now"), {}, "prepare COMMIT"),
    ],
)
def test_a_wrong_start_is_refused_before_anything_changes(
    server: dict[str, str], args: tuple[str, ...], change: dict[str, str], said: str
) -> None:
    done = run(*args, env={**server, **change})
    assert done.returncode == 2 and said in done.stderr
    assert calls(server) == []


def test_another_commit_or_another_node_stops_the_preparation(
    server: dict[str, str], tmp_path: Path
) -> None:
    done = run("prepare", COMMIT, env={**server, "FOUND": "b" * 40})
    assert done.returncode == 2 and "another commit came" in done.stderr
    assert not any("uv sync" in c for c in calls(server))
    other = tmp_path / "other"
    other.write_text("not the archive the sums name")
    done = run("prepare", COMMIT, env={**server, "SERVED": str(other)})
    assert done.returncode != 0 and "ready" not in done.stderr
    assert not (Path(server["SCALE_BASE"]) / "tools/node/bin/node").exists()


def test_the_service_goes_on_after_a_reboot_and_holds_no_secret(server: dict[str, str]) -> None:
    base = Path(server["SCALE_BASE"])
    profile = "tests/baselines/scale-profiles/qualifying.json"
    (base / "checkout" / profile).parent.mkdir(parents=True)
    (base / "checkout" / profile).write_text("{}")
    done = run("start", profile, env=server)
    assert done.returncode == 0, done.stderr
    unit = (Path(server["SCALE_UNITS"]) / "mendari-scale.service").read_text()
    command = re.search(r"^ExecStart=(.*)$", unit, re.M)
    assert command and command[1].endswith(
        f"scripts/qualify_scale.py run --profile {profile} --work {base}/run"
    )
    assert "User=mendari-scale\n" in unit and "WantedBy=multi-user.target" in unit
    assert "systemctl enable -q mendari-scale.service" in calls(server)
    for text in (unit, SCRIPT.read_text()):
        assert not re.search(r"(?i)(password|secret|token|key)\s*=", text)


def test_the_reports_are_collected_and_the_database_is_not(server: dict[str, str]) -> None:
    base = Path(server["SCALE_BASE"])
    work = base / "run"
    for name in ("stages/typescript.json", "logs/a/server-1.log", "stores/first/seed.db"):
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        (work / name).write_text(name)
    for name in ("run.json", "report.json", "postgres.secret"):
        (work / name).write_text(json.dumps(name))
    done = run("collect", env=server)
    assert done.returncode == 0, done.stderr
    made = base / "scale-report.tar.gz"
    assert done.stdout.split()[0] == hashlib.sha256(made.read_bytes()).hexdigest()
    with tarfile.open(made) as archive:
        files = {member.name for member in archive if member.isfile()}
    assert files == {"run.json", "report.json", "stages/typescript.json", "logs/a/server-1.log"}


def test_another_run_starts_only_once_the_last_one_is_stopped_and_set_aside(
    server: dict[str, str],
) -> None:
    base = Path(server["SCALE_BASE"])
    assert run("reset", env=server).returncode == 2  # no run yet
    (base / "run").mkdir()
    (base / "run/run.json").write_text("{}")
    running = run("reset", env={**server, "ACTIVE": "1"})
    assert running.returncode == 2 and "stop the run first" in running.stderr
    assert (base / "run/run.json").exists()
    done = run("reset", env=server)
    assert done.returncode == 0, done.stderr
    assert any("qualify_scale.py clean --work" in c for c in calls(server))
    assert list((base / "run").iterdir()) == []
    kept = [path for path in base.glob("run-*") if (path / "run.json").read_text() == "{}"]
    assert len(kept) == 1


def test_the_node_is_the_one_the_workflows_pin() -> None:
    pinned = re.search(r'NODE_VERSION: "(.+)"', WORKFLOW.read_text())
    assert pinned and f"NODE=v{pinned[1]} " in SCRIPT.read_text()


def test_the_files_the_script_names_are_here() -> None:
    text = SCRIPT.read_text()
    for name in set(re.findall(r"(?:notes|scripts|tests)/[\w./-]+\.(?:md|py|json)", text)):
        assert (ROOT / name).is_file(), name
    assert (ROOT / "verifiers/log/package-lock.json").is_file()
