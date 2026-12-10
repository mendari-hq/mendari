# The log's test vectors

Cases for any implementation of [`docs/spec/log.md`](../../../docs/spec/log.md) (`mendari.log/1`).
`scripts/log_vectors.py` writes every file here but this one and `tree-sumdb.json` (Go's, made
apart), the same bytes each time; `--check` fails on any difference. The keys are made from fixed
seeds and sign nothing but these files. Everything here is synthetic.

A file is `{"format": "mendari.log-vectors/1", "file": "<name>", "cases": [...]}`. A case has a
`name`, an `input`, and an `output` that MUST be given exactly, or an `error` (a code of the
specification's section 11), with `at`, the index or size, where the case checks one. `from` names the
valid case a negative one changes. "(two codes)" in a name: two checks would fail, and the order the
specification writes them in gives this one, or, where both give one code, this place.

Bytes are base64 unless said; `hex` is lower case. A note or a JSON document in an `input` is a
string: take its UTF-8 bytes as they are. A **trust entry** is
`{"origin", "kind": "engine" | "registry", "from", "keys": ["<verifier key>", ...]}`.

| File | `input` | `output` |
|---|---|---|
| `canonical` (3) | `json`: a JSON text's bytes | `canonical`: its canonical text |
| `time` (7.1) | `time`: a leaf's time | `ms` |
| `leaf` (5) | `kind` (of the log) and `leaf`: `type` `event` (`seq`, `time`, `org`, `subject`, `kind`, `org_prev`, `prev_hash` and `event_hash` in hex, `nonce`), `bridge` (`origin`, `seq`, `time`, `head_hash` in hex) or `key` (`introduction`). With `payload`, the event's hash and stream key, computed from it, are the leaf's. A negative case has `kind` and `entry`, to decode | `entry`, and `leaf_hash` in hex. Decoding the entry gives the leaf back |
| `tree` (6.1) | `size`: of the tree whose leaf `i` has the hash `H(0x00 \|\| u64(i))` (`leaf_hash_rule`) | `root`, in hex |
| `inclusion` (6.3) | `index`, `size`, and in hex `leaf_hash`, `proof`, `root`; the same trees | `valid` |
| `consistency` (6.4) | `first`, `second` (sizes), and in hex `proof`, `first_root`, `second_root`; the same trees | `valid` |
| `note` (7, 10.1) | `entry` (a trust entry), `note`; with `clock`, 10.3 step 2 as well | the head: `origin`, `size`, `root`, `time`, and a registry's `recalls` |
| `keys` (7.4, 7.5) | `entry`, `log_keys` (the document, or `null` for none) and `size`; or with `note` in place of `size`; or `acceptance_key` (a public key's 32 bytes) and `root_introduction` | `entry`: the one in force at `size`; or the head; or `entry`: the root the introduction gives |
| `answer` (9.3) | `route`, `body` (the answer's bytes), `salt` (base64url); with `answer_sha256`, the one to compare with (`answer` where it differs) | `answer_sha256` |
| `receipt` (10.2, steps 1 to 8) | `entry`, `receipt`; with `pending`, the one kept; with `answer`: `route`, `body`, and `salt` where the caller supplied it | `index`, `size` (the head's), `subject`, `kind`, `event_hash` |
| `client` (10.3) | `entry` and `steps`, from an empty state with `T` 3,600,000 ms. A step: `source` (`engine`, steps 1 to 6, or `export`, steps 7 to 10), `note`, `clock`, `proof` (what the server gave as the proof between its head and the kept one, the smaller first), `log_keys` where served, and for the engine `newest` (the head is the newest the server offers) | `after`: after each step, `K` (`size` and `time`, or `null`), `I` (the `from` of each introduction past the trust entry), `U` (`[size, receipt time]` each), `fork` (evidence is kept), `code` where the step gave one, and `at` with `stale_export` |
| `stream` (10.5) | `entry`, `org`, `note`, `asked` (the index of the first leaf asked for, or `null`: from the start), `leaves` (`index`, `leaf`, `payload`, `proof`) | `leaves`: how many |
| `registry` (10.6) | `entry`, `kept` (a head the client accepted before: `note`, `clock`; or `null`), `version` (`<namespace>/<name>@<version>`), `note`, `proof` (between it and the kept head), `recalls`, `receipt`, `archive`, `digest` (the agent digest), `clock`, `max_age` (ms) | `K`: the head kept after the pull |

`logs/<case>/` is an export directory (8.2) and `expect.json`, which is not part of the export:
`{"entry", "valid": true, "leaves", "heads", "streams"}`, or `{"entry", "error", "at"}` with `at`
where the case checks it. `entry` is the log's root trust entry, and the check is 10.4's.

What each case is for, and the changes the tampered logs make: `notes/plans/e5-log-vectors.md`.
