# SPDX-License-Identifier: Apache-2.0
"""A command block on mendari.co (web/index.html) shows and copies its commands as they are typed,
and they run as they are: in Terminal on macOS and Linux, and in PowerShell or Command Prompt on
Windows. No command shows a `$ ` prompt, written in the page or drawn by a style sheet: a reader
types or copies what is shown, and `$` is a command no shell has ("'$' is not recognized" in
Command Prompt, "$: command not found" in bash). A note (`# ...`) is drawn by the style sheet
(`.note::before`), never written: Command Prompt has no `#` comment and hands `#` and what follows
to the program. A copy holds a block's text and nothing CSS draws, which is what this reads."""

from __future__ import annotations

import re
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PROGRAMS = {"git", "cd", "uv", "mendari"}


class _Copied(HTMLParser):
    """The text of each `<pre>` on a page, as a copy of the block holds it."""

    def __init__(self) -> None:
        super().__init__()
        self.blocks: list[str] = []
        self.inside = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "pre":
            self.inside = True
            self.blocks.append("")

    def handle_endtag(self, tag: str) -> None:
        if tag == "pre":
            self.inside = False

    def handle_data(self, data: str) -> None:
        if self.inside:
            self.blocks[-1] += data


def test_a_copied_command_block_is_only_commands() -> None:
    page = _Copied()
    page.feed((ROOT / "web" / "index.html").read_text(encoding="utf-8"))
    assert any("uv run mendari serve" in block for block in page.blocks)  # the quickstart is read
    for block in page.blocks:
        for line in block.splitlines():
            assert line.split(" ", 1)[0] in PROGRAMS, repr(line)  # no "$ " before a command
            assert "#" not in line, repr(line)  # and no "# ..." after it


def test_no_style_sheet_draws_a_prompt() -> None:
    for sheet in ("web/style.css", "hub/app/globals.css"):
        assert not re.search(r'content:\s*"\$', (ROOT / sheet).read_text(encoding="utf-8")), sheet
