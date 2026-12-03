# SPDX-License-Identifier: Apache-2.0
"""A git repository a test makes for itself, apart from the one it runs in: what a change is to
`scripts/check_coverage.py`, and what a branch holds to `tests/support/merge_base.py` and
`scripts/check_mutants.py`, read from a history made for the case."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Callable
from pathlib import Path


def git_in(folder: Path) -> Callable[..., str]:
    """`git` run in `folder`, with a fixed author and none of this machine's or this user's
    settings: what it printed, its last newline left off. A command that fails fails the test,
    with what git said."""
    environment = {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.org",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.org",
        "GIT_CONFIG_GLOBAL": "/dev/null",
        "GIT_CONFIG_NOSYSTEM": "1",
        "PATH": os.environ["PATH"],
    }

    def git(*arguments: str) -> str:
        done = subprocess.run(
            ["git", *arguments], cwd=folder, env=environment, capture_output=True, text=True
        )
        assert done.returncode == 0, f"git {' '.join(arguments)}: {done.stderr}"
        return done.stdout.rstrip("\n")

    return git
