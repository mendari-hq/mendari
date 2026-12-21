# The recovery journal's format

**What [ADR-0042](../../docs/decisions/ADR-0042-erasures-survive-a-restore.md) uses, and a draft for
the rest of [ADR-0040](../../docs/decisions/ADR-0040-replay-upgrades-and-recovery.md).** Mendari
writes and reads a journal's erasures, where a deployment enrols in one
(`src/mendari/core/recovery/lane.py`). Nothing writes the other restrictions yet, and their part may
change. This page has [synthetic vectors](../../tests/vectors/recovery-journal/README.md) and a
[verifier](../../src/mendari/core/recovery/journal.py), which imports nothing of Mendari.

MUST and MUST NOT are used as RFC 2119 has them.

## 1. What it shows

A journal holds the restrictions a restored database could have forgotten: what was erased,
revoked, held, denied or spent. A **generation** of it has two **lanes**, `emergency` and
`ordinary`, each a chain of signed batches that ends in a **seal**. A **cut** is a signed
statement of where both lanes ended.

Given a cut, both lanes and what the custodian says apart from them, the verifier shows that each
lane is whole from its start to its seal, in order, and signed at every batch by the keys in
force there. It does not show:

- that the custodian's marks are fresh. They must come from the independent custodian, never from
  beside the journal;
- that an intent was committed. One with no confirmation and no abort is given back as **open**, and denies,
  erases or consumes;
- what a tag names. Only a holder of the tag key can match one.

## 2. Values

- **Canonical JSON.** Every document is the one ASCII text that Python's
  `json.dumps(value, sort_keys=True, separators=(",", ":"))` writes. A verifier MUST refuse any
  other text of the same value, so a repeated name or a space is `malformed`.
- **Closed.** Every object has exactly the members written here. There is no `null`, no fraction
  and no free text.
- **Number:** a whole number from 0 to 2^53 - 1.
- **Id:** 32 lower-case hexadecimal digits, 128 random bits. `deployment`, each store's identity,
  `operation` and `recovery` are ids.
- **Digest:** 64 lower-case hexadecimal digits.
- **Tag:** `hmac-sha256:<epoch>:<64 hexadecimal digits>`. The epoch is that of the tag key, from
  1, with no leading zero (section 8).
- **Base64** is the standard alphabet with padding, and only its canonical form.

`framed(x)` is the length of `x` in 4 bytes, big-endian, then `x`. `C(v)` is the canonical JSON
of `v`. `D(label, x)` is `SHA-256(framed(label) || framed(x))`, written as a digest.

| Digest | Is |
|---|---|
| a lane's start | `D("mendari.recovery-lane-start/1", C({"deployment", "generation", "lane", "stores"}))` |
| a batch's | `D("mendari.recovery-batch/1", C(statement))` |
| an intent's | `D("mendari.recovery-intent/1", C(entry))` |
| a trust entry's | `D("mendari.recovery-trust/1", C({"epoch", "keys"}))` |
| a slot's name | `D("mendari.recovery-slot/1", the predecessor's 32 bytes)` |

## 3. Signed statements

A batch, an introduction and a cut each have a `statement` and `signatures`: a list of
`{"algorithm", "signature"}`, `ed25519` first and then `mldsa65`, each at most once. Every
signature is over `C(statement)`. ML-DSA-65 takes the statement's `format` as its FIPS 204
context. Ed25519 has none, and the same string is inside what it signs.

**What must sign comes from the trust entry, never from the document**
([ADR-0035](../../docs/decisions/ADR-0035-signatures-ready-for-a-post-quantum-algorithm.md)). A
trust entry is an `epoch` and its `keys`: one `ed25519` key, then at most one `mldsa65` key, each
`{"algorithm", "public"}`. Each key of the entry MUST have signed (`missing_signature`). A
signature that fails, or whose algorithm the entry does not hold, is refused (`signature`).

## 4. Batches

A lane is a file of batches, each one line ended by U+000A. A batch's `statement`:

| Member | Is |
|---|---|
| `format` | `mendari.recovery-journal/1` |
| `deployment` | the deployment's id |
| `stores` | the store scope: `engine`, `registry` or both, each with its store's identity |
| `generation` | from 1 |
| `fence` | the controller's fencing token, from 1 |
| `lane` | `emergency` or `ordinary` |
| `first` | the index in the lane of its first entry, from 0 |
| `count` | how many entries it has |
| `predecessor` | the digest of the batch before it, or the lane's start |
| `key_epoch` | the epoch of the trust entry that signs it |
| `entries` | the entries, in journal order |

**Limits.** A batch has 1 to 256 entries. An entry is at most 8 KiB (8,192 bytes) of canonical
JSON. A batch, its signatures included and its line's end not, is at most 256 KiB (262,144
bytes). A lane has at most 65,536 entries in one generation, so that what a verifier keeps of
the operations is bounded. That last limit is this draft's, not the ADR's.

**The successor slot.** A batch is published under the name of the slot its `predecessor` gives,
created only if nothing is there. One predecessor has one successor, and a lane's start is
different for each deployment, store scope, generation and lane. Whoever finds the slot taken reads what is
there and follows it.

**The fence** never goes down within a lane. The first seal of a generation raises it, and the
custodian then takes nothing but the other lane's seal: both have the one fence, which is above every
other batch's.

## 5. Entries

An entry is `{"type", "operation", "payload"}`.

| `type` | `payload` |
|---|---|
| `intent` | `store` (one of the batch's scope), `restriction` (`consume`, `deny`, `erase`, `hold` or `revoke`), and `targets`: one tag or more, ascending, none twice. For `erase` also `at`, when it was asked (seconds since 1970), and `facts`, a tag of how (section 8) |
| `committed` | `intent` (the intent's digest) and `witness`: `event:<digest>`, the chained event's hash, with `seq`, its place in the chain, from 1; or `state:<digest>`, where the change chains nothing, with no `seq` |
| `aborted` | `intent`: the change was refused, and can never be made by this operation |
| `start` | `anchor`, the store's last event when the generation began (`<seq>:<digest>`, or `0:-` for none); `carried`, how many intents of the generation before follow it; `horizon`, the oldest moment a backup can restore to (seconds since 1970, 0: not known); `journal`, a random id the first generation's start gives and each later one repeats, so that two journals made with the same keys are told apart; `previous`, the digest of where the generation before ended, or 64 zeros for none; and `tags`, a tag that shows which tag key is in use (section 8) |
| `acknowledged` | a person took responsibility for a refusal that could not lift by itself: its `state` (`erasures_unknown` or `erasures_incomplete`), `listed`, the digest of what they were shown, and `by`, a tag of who |
| `seal` | `recovery`, the id of the recovery run that sealed the generation |

- An operation has one intent, in one lane. The same entry again is a retry and counts once. The
  same id with another intent, or another witness, is refused (`operation`).
- A `committed` or `aborted` entry comes after its intent, in the same lane, under the same
  operation, and names the intent's digest (`intent`). One operation has one of the two.
- **A start** is only the first entry of `ordinary` (`start`). It and an acknowledgement have an
  operation id of their own.
- **The seal** is the only entry of its batch, with an operation id of its own. Its fence is above
  that of every earlier batch in the lane: the recovery fenced the old controller first. Nothing
  follows it (`sealed`), and a lane that ends with no seal is refused (`unsealed`), since a cut
  tail looks the same.

Nothing here holds patient data, an argument, a name, a reason, a label, a key or an unkeyed hash
of a guessable value.

## 6. Keys

The root trust entry is pinned outside the journal and the database. A later one comes from an
**introduction**, whose `statement` has:

| Member | Is |
|---|---|
| `format` | `mendari.recovery-key/1` |
| `deployment`, `generation` | as in a batch |
| `epoch` | one more than the entry before it |
| `after` | the digest of the trust entry before it |
| `keys` | the whole new entry's keys |
| `at` | for each lane, `first` and `predecessor` of the first batch the new entry signs |

It has `signatures` by every key of the entry before it, and `accepted`, in the same form, by
every key of the new one. The new entry MUST keep every algorithm the old one had and change at
least one key. It MUST NOT bring back a key that an earlier entry dropped, and neither lane's
`first` goes back.

The entry in force at an index of a lane is the last one whose `first` is at or before it. A
batch names that entry's epoch, and MUST NOT run across the next one's `first` (`key_epoch`). In
each lane a batch MUST start at each introduction's `first`, with its `predecessor`
(`introduction`). So an introduction made later for another history does not fit this one.

## 7. The cut

A cut's `statement`, at most 256 KiB with its signatures:

| Member | Is |
|---|---|
| `format` | `mendari.recovery-cut/1` |
| `deployment`, `stores`, `generation` | as in a batch |
| `fence` | the fence of both seals |
| `recovery` | the id both seals name |
| `key_epoch` | the epoch of the last trust entry, whose keys sign the cut |
| `introductions` | every introduction since the root, in order, at most 16 |
| `lanes` | for each lane: `batches`, `entries`, `bytes`, `head` (its last batch's digest) and `sha256` (of the file) |

`head` covers the statements alone. `sha256` covers the signatures too.

**What the verifier is told apart from the cut** is one document, at most 256 KiB, with a `format`
of `mendari.recovery-trusted/1`, `deployment`, `stores`, `generation`, the `root` trust entry, and
the custodian's current `fence` and `marks`, an `entries` and a `head` for each lane.

## 8. Tags

`tag(key, label, fields)` is `HMAC-SHA256(key, framed(label) || framed(field) ...)`, written with
the key's epoch. The key is the deployment's alone: not the input-hash key, not a signing key, and
never the keeper's. Text fields are UTF-8.

| Label | Fields, in order |
|---|---|
| `mendari.recovery-subject/1` | deployment, store, what kind of subject it is, the subject's id |
| `mendari.recovery-proposal/1` | deployment, organization, decision id, the action's declared name, the canonical argument bytes |
| `mendari.recovery-facts/1` | the operation's id, then `reason` and `request` or `error`; or `retention_days` and their number; or `round_closed` and nothing |
| `mendari.recovery-tag-key/1` | deployment |
| `mendari.recovery-person/1` | deployment, the person's name as given |

The kinds of a subject an erasure names are `input` (a decision's id), `note`, `written_item` and
`round`. A `facts` tag is read by trying what it can hold: two reasons, a round's close and the
retention days a deployment can set. It is bound to its operation, so two are never seen to be equal.

The proposal's tag leaves out the generation, runner, attempt, request key and action id on
purpose (ADR-0040, "Durable proposal identity and settlement").

## 9. Verification

A verifier takes these steps in order, and stops at the first that fails. Where one step can give
several codes and a document earns two of them, either will do. It opens no connection,
reads no clock and looks for no credential. It MUST NOT let anything be used before the last step
passes: the caller keeps a private copy, verifies that, and then reads that.

1. Read what is trusted: its size (`bound`), its text and members (`malformed`) and its `format`
   (`version`).
2. Read the cut: its size (`bound`), its text and members (`malformed`), each `format`
   (`version`), at most 16 introductions (`bound`), and each lane's entries (`bound`).
3. `deployment` and `stores` are those trusted (`deployment`). A `generation`, `fence` or lane's
   `entries` below what is trusted is an old cut (`stale`). A later generation is refused too
   (`generation`).
4. Walk the introductions from the root. Each is of the trusted deployment (`deployment`) and
   generation (`generation`), keeps section 6's rules (`introduction`), and is signed and then
   accepted (`missing_signature`, `signature`). The cut's `key_epoch` is the last epoch
   (`introduction`).
5. The last entry's keys signed the cut (`missing_signature`, `signature`).
6. Both lanes are given (`lane`). Then for each, `emergency` first, batch by batch:
   1. the lane has fewer entries so far than the cut says (`cut`), then the line's size (`bound`) and its end (`truncated`), or no line at all (`unsealed`);
   2. the text and members (`malformed`, `version`), the number and size of the entries (`bound`);
   3. `deployment` and `stores` (`deployment`), `generation` (`generation`), `lane` (`lane`);
   4. `first`, `count` and `predecessor` follow from the batch before (`order`);
   5. the introductions and the epoch here (`introduction`, `key_epoch`);
   6. the signatures (`missing_signature`, `signature`);
   7. the fence (`fence`);
   8. the custodian's mark: a batch ends at `entries`, with that `head` (`fork`). A mark of 0 is
      the lane's start;
   9. each entry by section 5 (`operation`, `intent`, `seal`).
   10. after the seal, whose `recovery` is the cut's (`seal`), nothing (`sealed`). Its fence is the
       cut's (`fence`), every introduction was met (`introduction`), and the lane has the cut's
       `batches`, `entries` and `head` (`cut`), then its `bytes` and `sha256` (`checksum`).

It gives back, for each lane, its entries, batches and head and the open operations in journal
order. It holds one batch at a time, and for each operation its id and two digests: some
40 MB in Python with both lanes at their limit.

**Reading an open generation.** The journal's own writer, and whoever looks for an erasure a
restore undid, read a generation with no cut. The custodian's marks then say where it ends. Steps 1
and 6 are taken, with these differences: the root's keys alone are followed; each lane's batches end
exactly at its mark (`unsealed` where the file ends before it, `fork` where a mark is inside a batch
or the file goes on past it); no fence is above the custodian's (`fence`); a seal may be there or
not; and `ordinary` begins with a start (`start`).

## 10. Errors

An error is a code, and from step 6.1 on the lane and an index: the entry's own in step 6.9, and
before and after it the number of entries checked until then, which is the batch's `first`. It
never repeats what was read.

| Code | Says |
|---|---|
| `bound` | a limit is passed |
| `malformed` | not canonical JSON, or not the members and values written here |
| `version` | another format, or another version of this one |
| `deployment` | another deployment or store scope |
| `generation` | another generation |
| `lane` | a lane is not given, or a batch is another lane's |
| `stale` | an older cut than the custodian knows |
| `fork` | another history than the custodian's mark |
| `introduction` | an introduction is missing, out of place or not allowed |
| `key_epoch` | a batch names keys that are not in force there |
| `missing_signature` | a required signature is not there |
| `signature` | a signature fails, or is not one the entry asks for |
| `order` | a batch is missing, repeated or moved |
| `fence` | a fencing token went back, or a seal did not raise it |
| `operation` | one operation id, two different facts |
| `intent` | a confirmation with no such intent before it |
| `seal` | a seal among other entries, or of another recovery |
| `sealed` | something follows the seal |
| `start` | a start elsewhere than first in `ordinary`, or none where one is needed |
| `truncated` | the file ends inside a batch |
| `unsealed` | the file ends with no seal |
| `cut` | the lane is not what the cut says |
| `checksum` | the file's bytes are not what the cut says |

## 11. Left open

For the design review that would accept this, or the work that follows it:

- **A suffix from a snapshot.** ADR-0040's timed recovery starts at an authenticated snapshot.
  This draft verifies a generation from its start, and the snapshot has no format yet.
- **The next generation** carries erasures alone (a start's `carried`). How it carries other
  restrictions is open.
- **Proposal bindings, settlements and permits.** The entry types do not carry them.
- **A change of keys in a generation still open.** Reading one follows the root's keys alone, so the
  erasures' writer changes a key only with a new deployment id.
- **The limit of 65,536 entries a lane**, and the 16 introductions, are guesses until a journal is measured.
- **Ed25519's edge cases.** Two libraries may differ on a key of small order
  ([the log](../../docs/spec/log.md), section 7.2, refuses them). This draft leaves it to the library.
- **A second verifier**, in another language, as the log has.
