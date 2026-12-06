# SPDX-License-Identifier: Apache-2.0
"""The PHI detector (LP-20d, `core/phi_detect.py`): seven kinds found by file and line, on RE2,
never a matched value in a report, a log or an error; every file of the agents the repository
ships or tests with, synthetic datasets included, passes."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import pytest

from mendari.cli import main
from mendari.core import phi_detect
from mendari.core.phi_detect import KINDS, NAME_THRESHOLD, Finding, detect, detect_files, rejects
from tests.conftest import FIXTURE_AGENTS, ROOT, TRIAGE_DIR, cpu_time
from tests.support.timing import time_bound

# One planted line per kind: the value each holds is searched for in everything the detector
# says. Every value is made up.
PLANTED = {
    "ssn": ("SSN on file 219-09-9999 per intake", "219-09-9999"),
    "phone": ("call me back at 617-555-2368 tonight", "617-555-2368"),
    "record_number": ("chart MRN 00784512 attached", "00784512"),
    "birth_date": ("DOB 03/14/1961, still on the same dose", "03/14/1961"),
    "email": ("write to jdoe.patient@mailhost.net about it", "jdoe.patient@mailhost.net"),
    "street_address": ("now living at 4410 North Lake Drive with family", "4410 North Lake Drive"),
    "name": ("my name is Margaret and the refill is late", "Margaret"),
}


@pytest.mark.parametrize("kind", KINDS)
def test_each_kind_is_found_with_its_file_and_line(kind: str) -> None:
    line, _ = PLANTED[kind]
    text = "a first line with nothing in it\n" + line + "\n"
    assert detect(text, "data/test.jsonl") == [Finding(kind, "data/test.jsonl", 2)]
    report = detect_files({"data/test.jsonl": text.encode()})
    assert report.counts == {kind: 1} and rejects(report)


def test_no_report_log_or_error_holds_a_matched_value(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    text = "\n".join(line for line, _ in PLANTED.values())
    files = {"a.jsonl": text.encode(), "b.bin": b"\xff\xfe" + text.encode("utf-16-le")}
    report = detect_files(files)
    served = json.dumps(report.to_json())
    assert report.counts == {kind: 2 for kind in KINDS}  # b.bin read too, as UTF-16
    assert report.unread == ("b.bin",)
    for _, value in PLANTED.values():
        assert value not in served
        assert value not in caplog.text
        assert value not in repr(report)


def _shipped() -> dict[str, bytes]:
    """Every file of the bundled demo agent and of the test fixtures' agents, their synthetic
    datasets included."""
    files = {}
    for root in (ROOT / "agents", FIXTURE_AGENTS):
        for path in sorted(root.rglob("*")):
            if path.is_file():
                files[str(path.relative_to(ROOT))] = path.read_bytes()
    return files


def test_every_shipped_synthetic_dataset_and_agent_file_passes() -> None:
    """The measurement in the module's docstring, kept: no finding of any kind, names included,
    in the bundled demo agent and the test fixtures' agents, their synthetic datasets
    included."""
    files = _shipped()
    assert len(files) > 40 and any(path.endswith(".jsonl") for path in files)
    report = detect_files(files)
    assert report.findings == () and not rejects(report)
    assert NAME_THRESHOLD == 1


def test_re2_and_pythons_engine_agree_on_every_shipped_line() -> None:
    """The patterns were rewritten without lookaround for RE2: the same sources on Python's
    `re` find the same kinds on every line of every shipped text file, and on the planted ones."""
    ours, theirs = phi_detect.re2_patterns(), phi_detect.re_patterns()
    lines = [line for line, _ in PLANTED.values()]
    for raw in _shipped().values():
        try:
            lines += raw.decode("utf-8").split("\n")
        except UnicodeDecodeError:
            continue
    assert len(lines) > 4_000  # every line of every shipped file, not a few
    for line in lines:
        assert phi_detect.kinds_of(line, ours) == phi_detect.kinds_of(line, theirs)


def test_a_name_alone_is_not_a_finding_and_a_name_beside_a_birth_date_is() -> None:
    assert "Margaret" in phi_detect.names() and "Will" not in phi_detect.names()
    assert detect("Margaret asked about her refill") == []
    assert detect("Will Margaret's refill be ready?") == []
    beside = detect("Margaret Hughes, born 03/14/1961, asked about her refill")
    assert [finding.kind for finding in beside] == ["birth_date", "name"]
    assert detect("Mrs Garcia asked about her refill")[0].kind == "name"


def test_the_fictional_phone_range_and_example_domains_pass() -> None:
    for text in (
        "call 617-555-0123 any time",
        "fax (617) 555-0199",
        "cell 6175550142",
        "write to someone@example.org or a@b.test",
        "lab result 6175552368 cells per microliter",  # ten digits, no phone word: an id
        "a newborn, seen 03/14/2024",  # "born" inside a word
    ):
        assert detect(text) == [], text


@pytest.mark.parametrize("separator", [" ", "/"])
def test_a_phone_number_right_after_another_is_found(separator: str) -> None:
    """The character after a number (not a word character or a hyphen) was matched, as RE2 has
    no lookahead, and it is also the edge before the next number: one written in the range
    kept for fiction hid a real one right after it ("617-555-0100 617-555-1234" held no phone),
    on purpose or not. A number now ends at a word boundary, which matches no character, and
    the hyphen is checked apart, so the next one is found; on both engines."""
    for engine in (phi_detect.re2_patterns(), phi_detect.re_patterns()):
        for first, second in (("617-555-0100", "617-555-1234"), ("6175550100", "6175551234")):
            assert phi_detect.kinds_of(f"cell {first}{separator}{second}", engine) == ["phone"]
            assert phi_detect.kinds_of(f"cell {first}{separator}{first}", engine) == []


def test_a_long_hostile_line_costs_one_pass() -> None:
    """Lines built to make a backtracking engine search: on RE2 each is one pass."""
    hostile = [
        "1" * 2_000_000,
        ("a@" * 300_000) + "b",
        ("Mr " * 200_000) + "x",
        ("12 " + "Abc " * 3) * 100_000,
        ("born 1/1/1 " * 100_000),
    ]
    with cpu_time() as spent:
        for line in hostile:
            detect(line)
    assert spent() < time_bound(10.0)


def test_the_same_bytes_give_the_same_report() -> None:
    files = {"z.jsonl": "\n".join(line for line, _ in PLANTED.values()).encode(), "a.md": b"x"}
    first = detect_files(files).to_json()
    assert detect_files(dict(reversed(files.items()))).to_json() == first
    again = detect_files(files).to_json()
    assert json.dumps(first, sort_keys=True) == json.dumps(again, sort_keys=True)


def test_no_file_goes_unread_and_no_escape_hides_a_value() -> None:
    """Found by the security review of LP-20f: a file that is not UTF-8, a value written with
    JSON or YAML escapes, a value cut in two by the pieces of a long line, a path; and a YAML
    alias bomb, which cannot be read through, is refused."""
    phone = "617-555-2368"
    latin = f"Call Jane at {phone}\n".encode() + b"\xff"
    assert detect_files({"data/notes.txt": latin}).counts == {"phone": 1}
    escaped = json.dumps({"input": {"body": f"call me at {phone}"}}).replace("-", "\\u002d")
    assert "-" not in escaped
    assert detect_files({"data/x.jsonl": escaped.encode()}).findings == (
        Finding("phone", "data/x.jsonl", 1),
    )
    yaml_escaped = 'body: "call me at 617\\x2d555\\x2d2368"\n'
    assert detect_files({"tests/cases.yaml": yaml_escaped.encode()}).counts == {"phone": 1}
    boundary = phi_detect.MAX_LINE_CHARS - 5
    long = "x " * (boundary // 2) + "SSN 219-09-9999 on file"
    assert "ssn" in phi_detect.kinds_of(long)
    assert detect_files({f"data/Jane_{phone}.txt": b"x"}).findings == (
        Finding("phone", f"data/Jane_{phone}.txt", 0),
    )
    bomb = "a: &a [x, x, x, x, x, x, x, x, x, x]\n" + "".join(
        f"{chr(98 + i)}: &{chr(98 + i)} [*{chr(97 + i)}, *{chr(97 + i)}, *{chr(97 + i)}, "
        f"*{chr(97 + i)}, *{chr(97 + i)}, *{chr(97 + i)}, *{chr(97 + i)}, *{chr(97 + i)}]\n"
        for i in range(8)
    )
    bombed = detect_files({"x.yaml": bomb.encode()})
    assert bombed.unscannable == ("x.yaml",) and rejects(bombed)


def test_data_check_phi_reports_kinds_and_places(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    planted = tmp_path / "planted.jsonl"
    line, value = PLANTED["phone"]
    record = {"id": "c1", "input": {"message": {"body": line}}, "labels": {}}
    planted.write_text(json.dumps(record) + "\n")
    assert main(["data", "check", str(TRIAGE_DIR), str(planted), "--phi", "--json"]) == 1
    printed = capsys.readouterr().out
    [report] = json.loads(printed)
    assert report["phi"]["counts"] == {"phone": 1}
    assert report["phi"]["findings"] == [{"kind": "phone", "file": "planted.jsonl", "line": 1}]
    assert value not in printed
    assert main(["data", "check", str(TRIAGE_DIR), "--phi"]) == 0


# -- hostile encodings and values (survey W5) ----------------------------------------------------

# Every value is made up; the line holds four structural kinds and a name.
_WIDE_LINE = "Patient John Smith, SSN 219-09-9999, DOB 03/14/1961, call 617-867-5309\n"
_WIDE_KINDS = {"ssn": 1, "phone": 1, "birth_date": 1, "name": 1}


@pytest.mark.parametrize(
    "encoding", ["utf-16-le", "utf-16-be", "utf-32", "utf-32-le", "utf-32-be", "utf-16"]
)
def test_a_file_in_utf16_or_utf32_with_or_without_a_mark_is_read(encoding: str) -> None:
    """UTF-16 or UTF-32 without a byte-order mark is valid UTF-8 with NULs between the
    characters, and UTF-32 LE's mark starts with UTF-16 LE's: either way no pattern matched, and
    the file went in with the details in it. A file holding a NUL is now read in each of them."""
    data = ("a first line\n" + _WIDE_LINE).encode(encoding)
    report = detect_files({"notes.txt": data})
    assert report.counts == _WIDE_KINDS and rejects(report)
    assert {finding.line for finding in report.findings} == {2}
    assert report.unread == ("notes.txt",)


def test_a_wide_file_is_read_whatever_else_it_holds() -> None:
    """No share of NUL bytes is relied on: text with no ASCII in it, and a NUL character, around
    the details still leave them found."""
    text = "日本語の文書" * 500 + "\x00" + _WIDE_LINE + "é" * 500
    for encoding in ("utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"):
        assert detect_files({"n.txt": text.encode(encoding)}).counts == _WIDE_KINDS, encoding


@pytest.mark.parametrize(
    "mark", [b"\xff\xfe", b"\xfe\xff", b"\xff\xfe\x00\x00", b"\x00\x00\xfe\xff", b"\xff\xfe\x00"]
)
def test_a_mark_before_text_in_another_encoding_hides_nothing(mark: bytes) -> None:
    """A UTF-16 mark before ASCII text made the whole file read as UTF-16, where the text is
    noise; a UTF-32 mark that does not decode fell to the next reading. Every file that is not
    UTF-8 is read as Latin-1 too."""
    report = detect_files({"n.txt": mark + _WIDE_LINE.encode()})
    assert report.counts == _WIDE_KINDS and report.unread == ("n.txt",)


@pytest.mark.parametrize("prefix", [b"x", b"xy", b"xyz", b"\xff\xfe\x00"])
@pytest.mark.parametrize("encoding", ["utf-16-le", "utf-16-be", "utf-32-le", "utf-32-be"])
def test_wide_text_at_any_offset_is_read(prefix: bytes, encoding: str) -> None:
    """UTF-32 after one to three bytes of anything decoded to noise in every wide encoding, and
    went in (review of W5): with its NUL bytes left out, wide ASCII text reads as it is written
    wherever it starts."""
    report = detect_files({"n.txt": prefix + _WIDE_LINE.encode(encoding)})
    assert report.counts == _WIDE_KINDS and rejects(report), (prefix, encoding)


def test_a_nul_byte_adds_one_reading() -> None:
    """One NUL anywhere made the file read five times over (review of W5): now once more, as
    UTF-8 with its NUL bytes left out; a file that is not UTF-8 is read three times at most."""
    assert len(phi_detect._texts(b'{"a": "b"}\x00')[0]) == 2
    assert len(phi_detect._texts("SSN".encode("utf-16"))[0]) == 3  # its mark, Latin-1, no NULs
    assert phi_detect._texts(b"plain text") == (["plain text"], True)


def test_bytes_with_nuls_but_no_text_hold_no_finding() -> None:
    """Every byte value, in runs: a binary file read with its NUL bytes left out finds nothing."""
    data = bytes(range(256)) * 64 + bytes(1024) + bytes(reversed(range(256))) * 64
    report = detect_files({"icon.bin": data})
    assert report.findings == () and not rejects(report)


_SSN_JSON = '"123\\u002d45\\u002d6789"'
_SSN_YAML = '"123\\x2d45\\x2d6789"'
_BIG = "1" * 5000  # an integer past Python's 4,300 digits


@pytest.mark.parametrize(
    ("name", "body"),
    [
        ("notes.json", '{"ssn": ' + _SSN_JSON + ', "n": ' + _BIG + "}"),  # past 4,300 digits
        ("notes.json", '{"ssn": ' + _SSN_JSON + "}" + "," * 3),  # does not parse
        ("notes.json", "[" * 100_000 + _SSN_JSON + "]" * 100_000),  # past the recursion limit
        ("notes.jsonl", '{"a": 1}\n{"ssn": ' + _SSN_JSON + ', "n": ' + _BIG + "}\n"),
        ("notes.yaml", "ssn: " + _SSN_YAML + "\ns: !!set {a}\n"),
        ("notes.yaml", "ssn: " + _SSN_YAML + "\nseen: 2024-02-30\n"),
        ("notes.yaml", "ssn: " + _SSN_YAML + "\nflag: !!bool maybe\n"),
        ("notes.yaml", "ssn: " + _SSN_YAML + "\nbroken: [unclosed\n"),  # stops parsing after it
        ("notes.yaml", "[" * 5_000 + _SSN_YAML + "]" * 5_000),  # past the parser's depth
        # Stops parsing before it (review of W5): the scanner read nothing past the error.
        ("notes.yaml", "c: @bad\nssn: " + _SSN_YAML + "\n"),
        ("notes.yaml", "a:\n\t- b\nssn: " + _SSN_YAML + "\n"),  # a tab for indentation
        ("notes.yaml", "x: 1\x00\nssn: " + _SSN_YAML + "\n"),  # its reader refuses a NUL
        ("notes.yaml", 'c: @bad\nssn: "123\\x2d45\\x2d\\\n    6789"\n'),  # an escaped break
        # A quote missing before it: literals paired from the start read the gaps between them.
        ("notes.json", '{"a: 1, "ssn": ' + _SSN_JSON + ', "n": 1}'),
        ("notes.json", '{"a: 1, "ssn": ' + _SSN_JSON + ', "n": ' + _BIG + "}"),
        ("notes.jsonl", '{"a": 1}\n{"a: 1, "ssn": ' + _SSN_JSON + "}\n"),
    ],
)
def test_a_value_python_cannot_build_hides_no_escaped_value(name: str, body: str) -> None:
    """A JSON or YAML value Python cannot build (an integer of 5,000 digits, `!!set`, the date
    2024-02-30), or a file that does not parse, made the detector skip decoding the file, and an
    SSN written with escapes went through. Such a file is now read with every escape decoded
    where it stands, whatever precedes it (an error, a NUL, an unpaired quote), and a YAML one
    by its scanner's scalars as far as it parses too."""
    assert "123-45" not in body
    report = detect_files({name: body.encode()})
    assert report.counts == {"ssn": 1} and rejects(report), report
    lines = {finding.line for finding in report.findings}
    assert lines == ({2} if name.endswith(".jsonl") else {1})


def test_a_json_string_with_a_bad_escape_is_left_to_the_text() -> None:
    """An escape that does not decode is left as it is written, and the rest still read."""
    body = '{"a": "\\x", "ssn": ' + _SSN_JSON + ', "n": ' + _BIG + "}"
    assert detect_files({"x.json": body.encode()}).counts == {"ssn": 1}
    assert detect_files({"x.json": b'{"a": "\\x", "n": 1e}'}).findings == ()


@pytest.mark.parametrize(
    ("name", "body"),
    [
        ("deep/n.yaml", 'ssn: "x"\ns: !!set {a}\n'),  # a word of the bomb's in the path
        ("n.yaml", "note: nested: x\n"),  # and in the parser's snippet of the line
        ("anchors/alias.yaml", "a: [unclosed\n"),
    ],
)
def test_only_an_alias_bomb_is_unscannable(name: str, body: str) -> None:
    """A YAML file was refused as an alias bomb when its path or the parser's message about it
    held "deep", "nested", "alias", "anchor" or "expand" (review of W5): the bomb is now told by
    the parser's own exception, `YamlExpansion`, so such a file is read like any other."""
    report = detect_files({name: body.encode()})
    assert report.unscannable == () and not rejects(report), report
    assert detect_files({name: b"a: &a [*a]\n"}).unscannable == (name,)


def test_a_hostile_upload_is_refused_by_the_store(tmp_path: Path) -> None:
    """End to end, as the survey found it: `AgentStore.admit` stored an agent holding a UTF-16
    file without a mark, and one holding a YAML file with `!!set` beside an escaped SSN."""
    from mendari.core.agent_store import AgentStore, PhiRejected
    from mendari.core.audit import AuditStore
    from tests.test_agent_store import files_of, renamed

    files = files_of(renamed(tmp_path))
    hostile = {
        "notes.txt": _WIDE_LINE.encode("utf-16-le"),
        "notes.yaml": ("ssn: " + _SSN_YAML + "\ns: !!set {a}\n").encode(),
        "notes.json": ('{"ssn": ' + _SSN_JSON + ', "n": ' + _BIG + "}").encode(),
    }
    with AuditStore(str(tmp_path / "audit.db")) as store:
        agents = AgentStore(store, scratch=tmp_path / "scratch")
        for name, data in hostile.items():
            with pytest.raises(PhiRejected):
                agents.admit("clinic-a", {**files, name: data}, by="user-1", source="upload")
        assert agents.admit("clinic-a", files, by="user-1", source="upload").digest
