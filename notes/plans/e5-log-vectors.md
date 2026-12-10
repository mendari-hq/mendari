# Wave E5: the log's test vectors

The vectors for [ADR-0039](../../docs/decisions/ADR-0039-the-log.md) and
[`docs/spec/log.md`](../../docs/spec/log.md). They are written in phase 0 of the build
(`e5-log.md`), before any engine code, and are the only thing the two verifiers share.

## Where, and in what form

- **Directory:** `tests/vectors/log/`, committed. Every file has the shape of spec §13:
  `{"format": "mendari.log-vectors/1", "file": "<name>", "cases": [...]}`, each case a
  `name`, an `input`, and either an `output` or an `error` (a code of spec §11, with `at`,
  the place that section gives it, on every case that has one; a case without fails at none).
- **Made by** `scripts/log_vectors.py`, deterministically: keys from fixed seeds
  (`H("mendari.log-vectors/1 key " || name)` as the Ed25519 seed; the ML-DSA-65 keys from the
  same seed through FIPS 204's key generation), nonces and salts from
  `H("mendari.log-vectors/1 nonce " || u64(i))`, times fixed, and the verifier's clock given in
  each case's input that needs one. `--check` regenerates in memory and fails on any
  difference; CI runs it, as `scripts/demo_agent_data.py --check` runs.
- **Not only from the first implementation.** The tree vectors are checked once, in phase 0,
  against a third implementation, Go's `golang.org/x/mod/sumdb/tlog`, which hashes as RFC
  6962 and RFC 9162 do. The throwaway Go program and its output are kept in the plan's working
  folder (`notes/plans/e5-trials/`), and `tree-sumdb.json` records the roots and proofs it gave
  for sizes 1 to 300 and 10 larger sizes. `test_log_vectors.py` checks that `tree.json`,
  `inclusion.json` and `consistency.json` agree with it.
- **Each negative case changes one thing** from a named valid case (`"from": "<name>"`), so a
  verifier that fails it for another reason is caught: the expected code is the one that thing
  breaks.
- **Where two codes could apply**, a case says which one the order of spec §10 gives (marked
  "two codes" below), so two verifiers that check in another order disagree in CI, not in the
  field. Each two neighbouring checks of §6.3, §6.4, §7.5 and §10 that one input can fail with two
  codes, or at two places, have such a case.
- **A cap has a valid case at it beside the refused one just past it**, the largest document kept
  small by `<name>_bytes` (the spaces to add after it).
- **Signatures of odd shapes are made in integers** (`tests/support/log_points.py`): a key or an `R`
  of small order with the signature fitted to it, so that the equation holds and only the point is
  refused; an `S` with `L` added; an `R` or a key with a part of small order. The 14 encodings come
  from the curve's arithmetic, not from a list. No signature can be fitted to a key whose `y` is not
  reduced and that is of no small order (nobody knows its scalar): that case is there, and an
  implementation that reduces `y` refuses it too, by the equation.
- **The second verifier's author proposed cases from the page alone** (2026-12-10, 187 of them).
  Each that held a check no case here held was added, made by this generator with its own keys.
- **A check of a size has a case whose hashes agree.** A proof cut or grown against an honest
  root is refused by the root alone, so the sizes' own checks have cases whose roots are the ones
  the wrong proof leads to.

## The files

| File | What it covers | Valid cases | Negative cases (code) |
|---|---|---|---|
| `canonical.json` | §3: JSON text in, canonical text out | key order by code point (U+FFFF before U+1F600); escapes `\b \t \n \f \r`, U+0001, U+007F, U+00E9, U+1F600 as surrogates; floats `1.0`, `0.1`, `1e-07`, `1e+16`, `1.2345678901234568e+17`, `-0.0` kept; lexemes Python never writes kept verbatim: `1E5`, `1e5`, `1.50`, `-0`, `0.10`; integers; nesting 64 and 256 deep, of arrays and of objects; white space wherever JSON has it | duplicate key, lone surrogate, `NaN`, `Infinity`, `+1`, `01`, `.5`, `-`, `1e`, a digit that is not ASCII, invalid UTF-8; nesting 257 deep; each place the grammar can break (an escape of three digits, with a letter past `f`, a sign, a space or an underscore, or unknown; a comma, a colon, a value or an end missing; a comma more; a key that is no string; a literal cut or in upper case; a space JSON does not have) (`malformed`) |
| `time.json` | §7.1: a leaf's `time` in, `ms(time)` out | the epoch (`1970-01-01T00:00:00.000+00:00` → 0); a day's last millisecond (`.999` at `23:59:59`); 29 February 2024 and 2000; 31 December of a year; a time from each release's form (0.1.0's `isoformat(timespec="milliseconds")`, E2's database clock) | 29 February 2100 and 2023; month 13; `24:00:00.000`; `23:59:60.000`; seconds with 2 or 6 decimals; offset `Z`; offset `+01:00`; the year 0000 (`time`) |
| `leaf.json` | §5: fields in, entry and leaf hash out, and back | `decision.created`, `output.held`, `action.proposed`, `automation.held` (`org` null, the deployment's stream), `input_hash.epoch` (deployment kind), a stream's first leaf (`org_prev` 0), a 63-byte organization id; a subject of 255 bytes; the bridge of an empty chain and of a chain; a key leaf; a registry leaf of each namespace rule of the stream key (§4: payload `namespace`, payload `agent`, subject `namespace:<ns>`, none) and a version subject of 192 bytes; a `seq` and an `org_prev` of 2^64 - 1; U+001F in `org`, which the chain's hash does not hold; a payload `agent` with no `/`; a registry `agent.published` leaf whose payload `org` is `null`, and one whose payload `org` is a claiming organization's id, each with `org` the namespace | unknown label, label of another kind of log, one byte left over, a field one byte short, a framed length past the entry, `time` 256 bytes, `subject` 256 bytes, an event entry of 1,025 bytes, a key leaf of 16,449 bytes, invalid UTF-8, U+0000 in `org`, U+001F in `subject` or `kind` (`leaf`) |
| `tree.json` | §6.1: leaf hashes in, root out | sizes 1 to 64, 255, 256, 257, 65,535, 65,536, 65,537 (the large ones by leaf hash seed, not listed) | none: a root is computed, not checked |
| `inclusion.json` | §6.3 | every index of sizes 1 to 17; first, middle and last of 255, 256, 257, 1,000,003; leaf 2^62 of 2^62 + 1; a proof of 63 hashes | index equal to size, path one short, one long, two hashes swapped, one bit of a hash flipped, a left/right confusion at the last level, size 0, an index past the size, or a proof past the tree's top or short of it, or hashes of 31, 33 or 0 bytes, whose hashes lead to the root given (`inclusion`); 64 hashes, alone and with an index past the size (`too_large`) |
| `consistency.json` | §6.4 | every pair of sizes 1 ≤ m ≤ n ≤ 17; powers of two as m; m = n with an empty proof; 1,000 to 1,000,003; 2^62 and 2^62 + 1 to the next size; a proof of 64 hashes (3 to 2^63 - 1) | m > n, m = 0, empty proof for m < n, m = n with a proof, a hash dropped, two swapped, roots exchanged, a flipped bit, a proof past the second tree's top or short of it, from the larger to the smaller, or between equal sizes, whose hashes lead to the roots given, no proof between two sizes given one root, a byte moved from one hash to the one before (33 and 31 bytes) with the roots it leads to (`consistency`); 65 hashes, alone and with m > n (`too_large`) |
| `note.json` | §7: text and key in, parsed head out; a trust entry and a note in, accept or code | an Ed25519 head; the registry's with `recalls`; a note with an extra signature by an unknown key (ignored); a note with an ML-DSA-65 line, Mendari-named, beside an Ed25519 one, against an entry of the Ed25519 key only (the second line ignored) and of both (both checked); a trust entry of two keys, both signing; a head time equal to the verifier's clock plus 600,000 ms; a note of 16 KiB, an origin of 255 bytes, a size and a time of 2^63 - 1; a head by a key made in integers, and by a key with a part of small order whose signature fits | no final `\n`; a blank line inside the text; `size` with a leading zero, negative or 0; root 31 bytes; `time` not decimal or with a leading zero; an unknown extension line; a missing `time`; `time` or `recalls` with no word before its value; an origin starting `mendari.`; an empty origin; an introduction's text given as a head; a line of a key not held with U+0000, a tab, U+007F or `+` in its name, or no name; a line that starts after U+2028; a byte order mark (`malformed`); 16 KiB and a byte, 5 lines (the last ended or not), an origin of 256 bytes, each also with a fault of form (`too_large`, two codes: a cap is checked before the form of what it bounds); origin not the entry's (`origin`); a required key absent (`missing_signature`, the stripped-hybrid case among them); a signature over a text one byte changed; a known key's line that fails beside a good one; an ML-DSA-65 line whose `key_id` is computed with a type byte instead of the name (`missing_signature`: it matches no key); a signature one byte short or long, of each algorithm; each of the 14 encodings of a point of small order as the key and as `R`, the signature fitted; an `S` with `L` added; an `R` with a point of small order added; a key with a part of small order and a signature that does not fit; a key whose `y` is not reduced, or that is no point (`signature` for the others) |
| `keys.json` | §7.4, §7.5: a root entry, introductions and a head size in, the entry in force out; a head in, accept or code | `mendari.log-keys/1` with one key; a successor introduced at `from` 1,000 (the entry in force at 999 and at 1,000); an ML-DSA-65 companion added; an entry of Ed25519 and ML-DSA-65, both signing; a registry's root introduction signed by its acceptance key; a verifier holding a later entry, alone and with a key document whose root is before it (the entry held at 1,999, the next one at 2,000); a root of two keys in the other order; a document of 256 KiB; 16 introductions | a later entry the document's introductions do not make, by its key or its `from` (`keys`); an introduction signed by the new key only; by the old key only (no proof of possession); by one key of a two-key entry (`missing_signature`); introductions out of order, or two of one `from`; an introduction from the root's own size; a root that is not the trust entry, by its key, its `from`, a key more or a key less (`keys`); a root introduction by an acceptance key of small order (`signature`); a head of size 1,000 signed by the old key only; a head of size 999 signed by the new key only; a head below a held entry's `from` (`missing_signature`); 3 keys in an entry, 17 introductions, each also in no form, 256 KiB and a byte (`too_large`); each member missing, or one more, in the document and in `root`; keys or introductions that are no list; an introduction from 0; a key id of another form; an Ed25519 key with another type byte or none; a member written twice; a key of another length under the key id its bytes give; an introduction's or a root introduction's line with no word before its value, or of another format (`malformed`); a root with no key, two of one algorithm, one of another name, one under another key id, from 0, or of a kind there is not (`malformed`); two codes: the order of §7.4 for an introduction (`from`, origin, E's keys, the new key), each introduction whole before the next, every text before the document's origin, a text's lines and the document's members each in their order, a missing member at its place, members not named after the named ones of their object, each key's name as that key is read, a key with no two `+` before its name's cap |
| `answer.json` | §9.3: an answer's bytes, the route and a salt in, `answer_sha256` out | `/decide` answers with floats, non-ASCII text, an empty `actions`, nested `outputs`; one with `notice`, `receipt` and `replay` present, which the view leaves out; one with a released action and its `release` token, which the view leaves out; `actions` that are no array or hold what is no object, and `outputs` of null, each kept as it is; the same decision as `POST /api/agents/{namespace}/{name}/fhir/decide` and `POST /api/smart/decide` answer it (`decision` member, `task`, `notice`, `receipt`), giving the same `answer_sha256` when no `outputs` are served; a replay with `replay.complete` true | salt of 31 or 33 bytes, of 29 or 35 (whose base64url decodes), or not base64url; a member written twice (`malformed`); a float re-written by a JSON parser (`1.0` as `1`); a member added to `D`; a `release` token moved out of its action; `outputs` dropped; an incomplete replay (`answer`) |
| `receipt.json` | §10.2 | a `decision.created` receipt under PHI mode `off`, `hash` and `encrypt` (payloads differ only in digests and ids); with and without `event`; with an answer and its salt; with two salts of which the first in the order of §10.2 step 7 is the right one (each of the three pairs); with its pending receipt kept, with or without `answer`; a receipt and a pending one of 32 KiB; a receipt for an `action.receipt` event (E4's effect receipt, proved as any event); a registry receipt against a `registry` entry; registry receipts of `agent.published` with payload `org` `null` and with payload `org` a claiming organization's id, the leaf's `org` the namespace in both (§4) | a pending receipt (`pending`, two codes: its members §9.1 does not name would be `malformed`, and `pending` is checked first); each member of a receipt and of a pending one missing, of another type, length or alphabet, or one more (`malformed`); a hash of the proof of 31 or 33 bytes (`malformed`, not `inclusion`); U+0000 in the payload (`malformed`, two codes); 32 KiB and a byte, 33 KiB, 64 hashes (`too_large`); two salts of which the first is the wrong one, an answer the event committed to with no id or a number for one, a payload with no `answer_sha256` or a null one (`answer`); a head from another origin (`origin`); index past the head (`inclusion`); a leaf of the bridge, a key leaf, an engine leaf against a `registry` entry (`leaf`); a full receipt whose `event_hash` or `subject` is not its pending one's, with `record_sha256` changed and `answer_sha256` kept (`event_hash`); a payload changed (`event_hash`); payload `org` not the leaf's (`event_hash`); a registry leaf whose `org` is the payload's claiming organization instead of the namespace (`event_hash`); another decision's id as `subject`, an answer changed (`answer`); a proof of another index (`inclusion`); an `origin` in no origin's form (`origin`) and a payload that is no JSON (`event_hash`), each only a string at step 1; a payload the leaf did commit to that is no JSON, no object, or has a member twice; a receipt or a pending one with a member twice, a lone surrogate, a byte order mark (`malformed`); two codes for each step and the next |
| `client.json` | §10.3: a sequence of steps (a head from the engine, with the proof the client would fetch and the engine's `log-keys.json` where it serves one; or an export check, with the export's `checkpoint` and `log-keys.json` from one snapshot), the client's clock at each, and after each the state (`K`, `I`, `U`, the evidence of a fork: its two notes and the proof, or its two lists) and the code with its place | none kept, then larger and consistent; equal (the later time kept); smaller and consistent (`rolled_back` reported once, and not again after a heartbeat of the kept size); an export check before any head is kept (no code, `K` still empty); a time equal to the kept one; across a key rotation, the introduction taken from the export; the engine's introductions taken between export checks and agreeing with the export's at the next (a prefix either way); a trust entry later than the export's root (what is past the entry taken, the next introduction's key accepted), and the same with the part of the list before the entry cut, its root from its own size, from 7, or the entry itself (no `fork`: nobody needs a key for that); **one introduction in two forms**, a line by another key added or its lines turned, in the list held or the one served (no `fork`: the texts are one); an export head signed by a key that only the export's `log-keys.json` introduces (verified against it); the export behind the kept head (smaller, consistent: no report, never `rolled_back`); an honest export a minute behind a client that accepts a head every 10 minutes for 30 hours, checked hourly (no report at any check; `U` emptied of what each export covers); the export ahead and consistent; a head carried 600,001 ms ahead by a clock jump, refused (`time`, not kept), then the same head accepted once the clock is 1 ms past the bound | equal size, other root (`fork`); larger, its own tree's proof showing the fork (`fork`); smaller, the kept head's tree's proof showing it (`fork`, two codes: not `rolled_back`), and with its own tree's, which shows nothing (`consistency`); larger than a kept size that is a power of two (`consistency`: no proof shows that fork); **a proof that fails between two consistent heads**, damaged, missing, cut or with a byte moved between two of its hashes (`consistency`) or of 65 hashes (`too_large`), from the engine and at an export check: no evidence, the state as it was, the same head accepted with the right proof, and `stale_export` still given once it is due; introductions taken with a head that is refused (kept); one introduction signed at two times, two introductions past a later entry (`fork`); larger with an earlier time (`time`); larger and both not consistent and earlier in time (`fork`, two codes); a head 600,001 ms ahead of the clock (`time`); the export not consistent with the kept head (`fork`); the export behind a head kept for more than `T` (`stale_export`); **a client kept on a fork past the exported size**, accepting a head every 10 minutes that extends its own while the export never passes the fork's point (`stale_export` at the fork's first head's size, at the first export check more than `T` after it, though its newest head is minutes old); **a retired key's introduction**: a key replaced at `from` 1,000, a client whose last head is at 900 and that took the export's list, then served by the engine an introduction at `from` 901 signed by the retired key and a key of the thief's (`fork`: the lists do not agree), and that log's head at 1,100 (`missing_signature` against the accepted entry); the engine's list not a prefix of the export's at the next export check (`fork`); a head at or past an accepted introduction's `from` signed by the key it replaced (`missing_signature`); another root after a heartbeat, or after another note of the kept head (the evidence holds the note kept: the later one, and the first of two of one time); **a clock set back between two heads**, the second of which has waited too long and the first has not (`stale_export` at the second's size); after a fork, every head, export check and key document, in form or not (`fork` with no place, before any other check, the state as it was) |
| `stream.json` | §10.5: an organization's leaves with payloads, a head, proofs | none served, where none was asked for; a stream of one leaf; of 300 leaves across two heads (two cases of 150, the second asked from its middle); a stream asked from its middle; a registry namespace's stream whose `agent.published` payloads carry `org` `null` and a claiming organization's id | a leaf left out (`org_walk`); a leaf of another organization added (`org_walk`); a leaf whose `org` was relabelled at integration, its payload's `org` the other organization's (`org_walk`); a payload changed (`event_hash`); a proof of another index, or of hashes of 33 and 31 bytes that lead to the root (`inclusion`); a proof of 64 hashes (`too_large`); U+0000 in a payload (`malformed`, two codes); a registry leaf labelled with its payload's claiming organization instead of the namespace (`org_walk`); a leaf labelled with another organization whose payload names the one asked for; a leaf whose `org_prev` is not below its own index, so that the walk goes back, repeats a leaf or comes before the one asked for (`org_walk`); two codes: each step for every leaf before the next |
| `registry.json` | §10.6 | a pull: fresh head, kept head consistent, version not recalled, its published event with the archive's digest; a heartbeat head (same size, later time); a recalled list ordered by bytes where `-` (0x2D), `.` (0x2E), digits, `/` (0x2F) and `@` (0x40) decide the order (`a-b/x@1.0.0`, `a/b-c@1.0.0`, `a/b@1.0.0`, `a/b@1.0.0-rc.1`, `a/b@1.0.10`, `a/b@1.0.9`); a list that grew by one recall since the kept head; a head 6 hours old, less 1 ms and to the millisecond, and 5 minutes old under the lowest maximum age; versions at the edges of their form (leading zeros, 64 bytes, names of 63); a list of 16 MiB; the first pull after a key was replaced, its key document served | a recalled version (`recalled`); head 6 hours and 1 ms old (`stale`); head 600,001 ms ahead (`time`); list whose hash is not the head's; list with a recall left out; list of another size or origin (`recalls`); list with a version twice, a name or a version not in the registry's form (each edge of it, the head committing to the list as it is), a member missing, more or of another form in the list or an item, size 0 (`malformed`); 16 MiB and a byte (`too_large`); a head by the new key with no key document served (`missing_signature`), one of another root (`keys`); a forked head (`fork`); a heartbeat of the kept size and root whose `recalls`, and list, leave out a recall the kept head commits to (`fork`); no proof from the kept head (`consistency`); a rolled-back head (`rolled_back`); a receipt with no `event` (`malformed`); a receipt for another head (`inclusion`); a published event of another version, of another `archive_sha256`, of another `digest`, of another kind, whose payload is the version's under another subject, or names another agent or version, or leaves out one of the four members, under the version's own (`artifact`); a list or a receipt with a member twice (`malformed`); two codes for each step and the next |
| `pulls.json` | §10.6, several pulls by one client: the state after each, as in `client.json` | two pulls, the second at a larger head; a key replaced between two pulls, its document served once and the key held at the third; a version refused and its head kept | a smaller head pulled twice (`rolled_back` each time, then a larger one accepted); pulls after a fork, one of them in no form (`fork`, before any other check) |
| `logs/<case>/` | §10.4: an export directory and `expect.json` (`{"valid": true, "leaves": n, "heads": n, "streams": n}` or `{"error": "<code>", "at": <index or size>}`) | `honest` (1,000 events, 3 organizations and the deployment's stream, 12 heads, one partial tile); `honest-271` (271 leaves, heads at 20, 60, 100, 150, 200, 256 and 271: what the tamper corpus changes, small so that the corpus is); `honest-two-keys` (an entry of Ed25519 and ML-DSA-65, both signing: the base of `stripped`); `honest-bridge-empty` (a log opened on an empty chain, its first head over the bridge alone); `honest-rotation` (140 leaves, a key replaced, its key leaf at index 100, heads on both sides); `honest-heartbeat` (two heads of one size, later time); `honest-skew` (a head whose signer's clock was behind the database's: its time is its newest leaf's); `honest-rotation-pending` (as `honest-rotation`, exported between the introduction and the head that covers its key leaf: `log-keys.json` lists it, no head covers index `from - 1` yet; valid, the key leaf not required); `honest-clock-jump` (leaves whose times a database clock that jumped an hour ahead carried forward, no head signed while the signer held, then a head covering them all; valid); `honest-held` (the tree of `honest-271` exported at its head of 200: tiles and bundles cut to 200, the narrower ones of the export before still there and not read); `honest-registry` (a registry's log, with a recall and a heartbeat); `honest-bridge-edge` (the first event at the bridge's `seq` plus 1 and its very time, and a head over the bridge alone whose time is before the bridge's); `honest-recalls` (a registry's log of several recalls, whose order in the chain is not their bytes', with heads before, between and after them); `honest-heads-line` (a line of `heads.jsonl` of 128 KiB) | the tamper corpus below |

### The tamper corpus (`logs/`)

Each is `honest-271` (or `honest-rotation`, `honest-rotation-pending`, `honest-two-keys`, or a
log of 31 leaves) with one change, made by the generator; `expect.json` names the code and
where. A case "with no earlier head" is the first 100 leaves of `honest-271` under one head.

| Case | The change | Expected |
|---|---|---|
| `rewrite` | a leaf an earlier exported head covers changed, tiles recomputed, the last head re-signed with the right key | `fork` at that earlier head's size (step 4: the tiles that give the last head do not give it). A leaf no exported head covers yet is not in the corpus: the folder cannot show its rewrite (spec §12) |
| `rewrite-unsigned` | a leaf's entry changed, tiles left | `tiles` at that leaf |
| `cut` | the last 100 leaves removed, a smaller head signed and appended | `rolled_back` at the new head |
| `cut-earlier` | as `cut`, and the new head's time earlier than the one before | `rolled_back` (two codes: size is checked before time) |
| `fork` | two heads of one size and different roots in `heads.jsonl` | `fork` at that size |
| `reorder` | two adjacent event leaves swapped, tiles and the last head made again | `fork` at the first earlier head that covers them |
| `reorder-fresh` | as `reorder` with no earlier head covering them | `chain` at the first of the two (its `seq` is greater than its predecessor's: only `chain` fails there) |
| `chain-before-order` | a leaf's `prev_hash` and its `seq` both wrong, with no earlier head | `chain` at that leaf (two codes) |
| `seq-rewrite` | a leaf's `seq` set below its predecessor's, the chain links kept, tiles and heads made again with no earlier head | `order` at that leaf |
| `drop` | an event leaf removed and the rest shifted, tiles and heads made again | `fork`; with no earlier head (`drop-fresh`): `chain` at that index |
| `backdate` | a leaf's `time` set before its predecessor's, tiles and heads made again | `time` at that leaf |
| `backdate-head` | a head's `time` set before a leaf it covers, not before the head before it, re-signed | `time` at that head's size |
| `bad-time` | a leaf's `time` written with an offset `Z` | `time` at that leaf |
| `org-skip` | an organization's leaf's `org_prev` pointed past its predecessor | `org_walk` |
| `bridge-hash` | the bridge's `head_hash` changed, tiles and one head made again with no earlier head | `chain` at leaf 1 (the bridge itself parses; leaf 1 no longer follows it) |
| `bridge-origin` | the bridge names another origin, as `bridge-hash` | `bridge` |
| `wrong-key` | the last head signed by another key | `missing_signature` |
| `stripped` | the trust entry holds two keys; the second's line removed from the last head | `missing_signature` |
| `rotation-old-key` | in `honest-rotation`, a head after the switch signed by the replaced key only | `missing_signature` at that head's size |
| `rotation-not-cosigned` | the introduction carries no signature by the new key | `missing_signature` (step 1) |
| `rotation-no-leaf` | the key leaf replaced by an event leaf, the rest made again | `keys` |
| `rotation-rogue-leaf` | a key leaf whose introduction `log-keys.json` does not list | `keys` at that leaf |
| `rotation-pending-covered` | in `honest-rotation-pending`, a later head appended that covers index `from - 1`, with an event leaf there and no key leaf | `keys` |
| `head-earlier` | two heads of one size in `heads.jsonl`, the second's time the earlier | `time` at that head's size |
| `bridge-cut` | leaf 0's entry one byte short, with no earlier head | `bridge` at 0 |
| `bridge-again` | a second bridge in place of an event leaf, with no earlier head | `leaf` at that leaf |
| `checkpoint-other` | `checkpoint` a valid head that is not the last of `heads.jsonl` | `malformed` |
| `heads-member-twice` | a line of `heads.jsonl` with `note` written twice | `malformed` |
| `tiles-past-head` | `honest-271` with its heads past 200 removed and its tiles as they were | `tiles`: a full tile does not stand in for the partial of 200 |
| `tile-changed` | one level-0 hash of a log of 31 leaves, which has no tile above | `tiles` (two codes: not `fork` at the earlier head) |
| `tile-longer` | 32 bytes after the level-0 tile, and an earlier head of another tree | `tiles` (two codes: not `fork`) |
| `keys-missing`, `bundle-missing` | `log-keys.json`, or an entry bundle, not there | `malformed`; `tiles` at the bundle's first leaf |
| `no-bridge` | leaf 0 is the first event's | `bridge` at 0 |
| `bundle-longer` | one byte after a bundle's last entry | `tiles` at the bundle's first leaf |
| `registry-recall-hidden` | in `honest-registry`, a heartbeat whose `recalls` leaves out the recall | `fork` at that size |
| `backdate-head-last` | a head's time that of the last leaf but one it covers, before its last | `time` at that head's size |
| `backdate-head-key` | in `honest-rotation`, a head whose last leaf is the key leaf, its time before the event before that | `time` at that head's size |
| `checkpoint-cut` | `checkpoint` one byte short | `malformed` |
| `heads-empty`, `heads-not-ended`, `heads-more-not-ended`, `heads-blank-line`, `heads-member-more`, `heads-no-note` | `heads.jsonl` with no line, its last line not ended, its last line again with no end, an empty line, a member not named, no `note` | `malformed` |
| `heads-line-long` | a line of `heads.jsonl` of 128 KiB and a byte | `too_large` |
| `entry-longest` | an entry of 65,535 bytes, the most a bundle can say, under its right hash | `leaf` at that leaf, never `tiles` |
| `bundle-cut`, `bundle-short` | a bundle one byte short; without its last entry | `tiles` at its last leaf |
| `bridge-no-seq`, `bridge-no-time`, `bridge-no-hash`, `bridge-seq-alone`, `bridge-time-alone`, `bridge-hash-alone` | one of the bridge's `seq`, `time` and `head_hash` that of an empty chain, or two of them | `bridge` at 0 |
| `bridge-bad-time` | the bridge's time with an offset `Z` | `bridge` at 0 |
| `first-seq`, `first-time` | the first event's `seq` the bridge's; its time 1 ms before the bridge's | `order` at 1; `time` at 1 |
| `first-seq-after-key`, `first-time-after-key` | the same, a key leaf between the bridge and the event | `order` at 2; `time` at 2 |
| `recalls-left-out`, `recalls-late`, `recalls-early`, `recalls-dropped-later`, `recalls-of-none` | heads of a registry's log whose `recalls` leaves a recall out, has it one head late or one early, drops one that an earlier head had, or names one where no leaf recalls | `recalls` at that head's size |
| `recalls-in-chain-order`, `recalls-other-version`, `recalls-other-event` | the right recalls in the chain's order; one under another version, or another `event_hash` | `recalls` at that head's size |

A wrong tile of level 2 needs 65,536 leaves: `test_log_tamper.py` makes that log, and no file holds
it.

Two faults in one log, each pair of neighbouring checks of §10.4 (two codes, or two places):

| Case | The faults | Expected |
|---|---|---|
| `keys-before-heads` | another root in `log-keys.json`; `heads.jsonl` in no form | `keys` |
| `heads-parsed-first` | the first head by another key; the second line in no form | `malformed` |
| `cut-wrong-key` | a smaller head, by another key | `missing_signature` at its size |
| `fork-earlier` | a head of the last one's size with another root and an earlier time | `fork` |
| `heads-before-checkpoint` | heads out of order; `checkpoint` not the last | `rolled_back` |
| `checkpoint-before-tiles` | `checkpoint` not the last; a tile missing | `malformed` |
| `tiles-before-fork` | a tile above level 0 changed; an earlier head of another tree | `tiles` |
| `fork-before-entries` | an earlier head of another tree; a bundle one byte long | `fork` at that head |
| `entries-before-leaves` | leaf 5 off the chain; leaf 20's entry not its hash's | `tiles` at 20 |
| `order-before-time` | a leaf's `seq` not greater, its time in no form | `order` |
| `time-before-walk` | a leaf's time and its `org_prev` both wrong | `time` |
| `leaves-in-order` | leaf 10's `org_prev`; leaf 20 off the chain | `org_walk` at 10 |
| `keys-after-leaves` | no key leaf at 100; leaf 130's `org_prev` | `org_walk` at 130 |
| `keys-before-times` | no key leaf; the last head before its last leaf | `keys` at 100 |
| `leaves-before-times` | leaf 20's `org_prev`; the first head before its leaves | `org_walk` at 20 |
| `time-before-recalls` | one head's time before its leaves, and its `recalls` wrong | `time` at that head's size |
| `recalls-before-next-time` | a head's `recalls` wrong; the next head's time before its leaves | `recalls` at the first one's size |
| `heads-line-long-cut` | a line of 128 KiB and a byte, in no form | `too_large` |
| `heads-line-before-long` | a line in no form; the next past the cap | `malformed` |
| `heads-long-not-ended` | the last line past the cap, and not ended | `too_large` |

The corpus names statement 6's six (rewrite, cut, fork, reorder, drop, backdate); the others
are what a verifier could skip by checking less.

### Engine cases (Python only, not vectors)

What only the engine can show is tested against the engine, not written as vectors: that the
served bytes of every decide route recompute `answer_sha256` (`test_log_answer_commitment.py`),
that a cut `COMMIT` then a retry keeps the salt (`test_log_answer_commitment.py`), that no
uncommitted head is observable (`test_log_integrator.py`), that the integrator refuses to
sign over altered tiles or over a tree that does not extend the head it knows outside the
database (`test_log_integrator.py`), that a pending receipt answered on the `_recorded_already`
path names the committed event's hash (`test_log_answer_commitment.py`), that racing
integrators on SQLite never commit heads out of the order of `(size, time)` and a heartbeat of
an equal time is skipped (`test_log_integrator.py`), that the signer holds while a clock jump
puts a head more than 300,000 ms ahead (`test_log_integrator.py`), and that exactly the three
routes of spec §9.1 carry `receipt` (`test_log_receipts.py`).

## How the verifiers consume them

- **Python** (`mendari/log_format.py`): `tests/test_log_vectors.py`, one test per case,
  parametrized by file and name, giving every output or error; and `tests/test_log_tamper.py`
  over `logs/`. In the core set (`-m core`) only `leaf`, `inclusion` and `receipt`, so the
  edit loop stays fast. The mutation job runs the same tests against `log_format.py`'s
  mutants.
- **TypeScript** (`verifiers/log/`): `node --test` over the same files, read from
  `../../tests/vectors/log` (the one path outside its folder it may read), with the same case
  names in its report. In Chromium (Playwright): a page that imports the compiled module and
  runs every case but `logs/`, which needs a file system, then reports the count; the test
  fails on any case that does not give its result. Until its ML-DSA-65 library is chosen, the
  cases that need ML-DSA-65 are listed by name as not yet run, and CI fails if that list grows.
- **Cross-runs** (CI job `log-verifiers`): the engine writes a live log under each database and
  PHI mode (`scripts/log_live_corpus.py`), and both verifiers check it and the tamper cases the
  generator makes of it; each verifier's result for each case must agree.
- **A new rule** in the spec gets its valid case and at least one negative case in the same
  commit; `test_log_vectors.py` fails when a code of §11 has no negative case anywhere.
