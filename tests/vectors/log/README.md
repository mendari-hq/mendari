# The log's test vectors

Cases for any implementation of [`docs/spec/log.md`](../../../docs/spec/log.md) (`mendari.log/1`).
`scripts/log_vectors.py` writes every file here but this one and `tree-sumdb.json` (Go's, made
apart), the same bytes each time; `--check` fails on any difference. The keys are made from fixed
seeds and sign nothing but these files. Everything here is synthetic.

A file but `tree-sumdb.json` (below) is
`{"format": "mendari.log-vectors/1", "file": "<name>", "cases": [...]}`; `tree`, `inclusion` and
`consistency` also have a member `leaf_hash_rule`, a sentence for a reader that says how their leaf
hashes are made. A case has a
`name`, an `input`, and an `output` that MUST be given exactly, or an `error` (a code of the
specification's section 11), with `at`, its place (an index or a size, by the same section): a case
with no `at` MUST fail at no place. `from` names the valid case a negative one changes. "(two codes)"
in a name: two checks would fail, and the order the specification writes them in gives this one, or,
where both give one code, this place.

Bytes are base64 unless said; `hex` is lower case. A note or a JSON document in an `input` is a
string: take its UTF-8 bytes as they are. Beside a document, `<its name>_bytes` is the size to bring
it to with spaces (U+0020) after it. A whole number may be past 2^53 (a size, an index, and a leaf's
`seq` up to 2^64 - 1): read its digits, not a float. A **trust entry** is
`{"origin", "kind": "engine" | "registry", "from", "keys": ["<verifier key>", ...]}`; the order of
its `keys` says nothing, and an `output` writes Ed25519's first.

| File | `input` | `output` |
|---|---|---|
| `canonical` (3) | `json`: a JSON text's bytes | `canonical`: its canonical text |
| `time` (7.1) | `time`: a leaf's time | `ms` |
| `leaf` (5) | `kind` (of the log) and `leaf`: `type` `event` (`seq`, `time`, `org`, `subject`, `kind`, `org_prev`, `prev_hash` and `event_hash` in hex, `nonce`), `bridge` (`origin`, `seq`, `time`, `head_hash` in hex) or `key` (`introduction`). With `payload`, the event's hash and stream key, computed from it, are the leaf's. A negative case has `kind` and `entry`, to decode | `entry`, and `leaf_hash` in hex. Decoding the entry gives the leaf back |
| `tree` (6.1) | `size`: of the tree whose leaf `i` has the hash `H(0x00 \|\| u64(i))` (`leaf_hash_rule`) | `root`, in hex |
| `inclusion` (6.3) | `index`, `size`, and in hex `leaf_hash`, `proof`, `root`; the same trees, but where a root is made to fit its proof | `valid` |
| `consistency` (6.4) | `first`, `second` (sizes), and in hex `proof`, `first_root`, `second_root`; as `inclusion`'s | `valid` |
| `note` (7, 10.1) | `entry` (a trust entry), `note`; with `clock`, 10.3 step 2 as well | the head: `origin`, `size`, `root`, `time`, and a registry's `recalls` |
| `keys` (7.4, 7.5) | `entry`, `log_keys` (the document, or `null` for none; with `log_keys_bytes` in some) and `size`; or with `note` in place of `size`; or `acceptance_key` (a public key's 32 bytes) and `root_introduction` | `entry`: the one in force at `size`; or the head; or `entry`: the root the introduction gives |
| `answer` (9.3) | `route`, `body` (the answer's bytes), `salt` (base64url); with `answer_sha256`, the one to compare with (`answer` where it differs) | `answer_sha256` |
| `receipt` (10.2, steps 1 to 8) | `entry`, `receipt`; with `pending`, the one kept; with `answer`: `route`, `body`, and `salt` where the caller supplied it | `index`, `size` (the head's), `subject`, `kind`, `event_hash` |
| `client` (10.3) | `entry` and `steps`, from an empty state with `T` 3,600,000 ms. A step: `source` (`engine`, steps 1 to 6; `export`, steps 7 to 10; or `receipt`, "A receipt"), `note` (of a `receipt` step, `receipt` in its place, with `pending` and `answer` as `receipt`'s input has them), `clock`, `proof` (what the server gave as the proof between its head and the kept one, the smaller first), `log_keys` where served, and for the engine `newest` (the head is the newest the server offers) | `after`: a state after each step (below) |
| `stream` (10.5) | `entry`, `org`, `note`, `asked` (the index of the first leaf asked for, or `null`: from the start), `leaves` (`index`, `leaf`, `payload`, `proof`) | `leaves`: how many |
| `registry` (10.6) | `entry`, `kept` (a head the client accepted before: `note`, `clock`; or `null`), `version` (`<namespace>/<name>@<version>`), `note`, `proof` (between it and the kept head), `recalls`, `receipt`, `archive`, `digest` (the agent digest), `clock`, `max_age` (ms; where it is absent, the default of 10.6); with `log_keys`, the key document served; with `recalls_bytes` in some | `K`: the head kept after the pull |
| `pulls` (10.6) | `entry` and `steps`, what one client is given from an empty state: a step with a `source` is one of `client`'s (here always `engine`: a head given apart from a pull, 10.3 steps 1 to 6), and any other is a pull, as `registry`'s input without `entry` and `kept` | `after`: a state after each step (below) |

A **state** (`client`, `pulls`) is what the client holds after a step, whether or not the step was
refused:

- `K`: the `size` and the `time` of the head kept, or `null`;
- `I`: the `from` of each introduction it accepted past the trust entry;
- `U`: `[size, receipt time]` of each head no export covers yet;
- `fork`: the evidence it holds, or `null`. Two heads are
  `{"notes": ["<the kept note>", "<the one served>"]}`, with `proof` (base64, as it was served) where
  their sizes differ, and `held` (the notes of `I` after that step) where `I` is not empty; two
  lists of introductions are `{"introductions": [["<note>", ...], ["<note>",
  ...]]}`, those the client held past its trust entry, then those served past it;
- `code`, where the step gave one, and `at`, where that code has a place.

`tree-sumdb.json` is what Go's `golang.org/x/mod/sumdb/tlog` gave for the same trees as `tree`'s
(leaf `i` has the hash `H(0x00 || u64(i))`, its `leaf_hash_rule`). It has no `cases`, and every hash
in it is hex:

- `roots`: an object, the root of the tree of each size, the size as a string of digits. Compute
  each (6.1): it MUST be the one given;
- `inclusion`: a list of `{"size", "index", "path"}`. `path` is the inclusion proof of leaf `index`
  in the tree of `size`: it MUST verify (6.3) with that leaf's hash and `roots[size]`;
- `consistency`: a list of `{"first", "second", "path"}`. `path` is the consistency proof between
  the trees of those two sizes: it MUST verify (6.4) with their two `roots`.

`logs/<case>/` is an export directory (8.2) and `expect.json`, which is not part of the export:
`{"entry", "valid": true, "leaves", "heads", "streams"}`, or `{"entry", "error", "at"}`, with no `at`
where the failure has no place. `entry` is the trust entry the
verifier holds, the log's root or a later one, and the check is 10.4's.

What each case is for, and the changes the tampered logs make: `notes/plans/e5-log-vectors.md`.
