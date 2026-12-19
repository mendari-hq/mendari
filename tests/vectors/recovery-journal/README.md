# The recovery journal's test vectors

Cases for a verifier of `mendari.recovery-journal/1`, as
[its page](../../../notes/plans/e6-recovery-journal-format.md) writes it. Mendari writes its
erasures ([ADR-0042](../../../docs/decisions/ADR-0042-erasures-survive-a-restore.md)); the rest is a
draft of [ADR-0040](../../../docs/decisions/ADR-0040-replay-upgrades-and-recovery.md)'s, and may
change.

`scripts/journal_vectors.py` writes every file here but this one, the same bytes each time, and
`--check` fails on any difference. The keys are made from fixed seeds and sign nothing but these
files. Everything is synthetic.

A file is `{"format": "mendari.recovery-journal-vectors/1", "file": "<name>", "cases": [...]}`. A
case has a `name`, an `input`, and an `output` that must be given exactly or an `error`, a code of
the page's section 10. With the error come `lane` and `at`, its place. Where they are absent, the
refusal has none.

| File | `input` | `output` |
|---|---|---|
| `digests` (sections 2 and 8) | one of `lane_start` (what the digest covers), `slot` (the predecessor), `trust` (a trust entry), `intent` (an entry) and `tag` (`under`, the tag key in base64, `epoch`, `label`, and `fields` as text, to take the UTF-8 of) | the digest, or the tag |
| `cuts` (section 9) | four texts, each to take the UTF-8 bytes of: `trusted`, `cut`, and the files `emergency` and `ordinary`, or `null` for a lane that is not given | `generation`, `recovery`, `key_epoch`, and for each of `lanes` its `entries`, `batches`, `head` and `open` operations |

`from` names the valid case a refused one changes. Its `input` holds only the members that differ,
and the others are that case's.

The 256 KiB limits of a batch, of a cut and of what is trusted have no case here, for their size
alone. `tests/test_recovery_journal_format.py` makes one on each side of each. No cut that verifies
is that long: 16 introductions of two keys each come to some 200 KB.
