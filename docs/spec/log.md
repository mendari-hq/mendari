# The log: `mendari.log/1`

Status: **Accepted** with [ADR-0039](../decisions/ADR-0039-the-log.md). The verifier
(`mendari/log_format.py`) and the test vectors (§13) are built; no engine writes a log yet. This
page is normative: a second implementer builds from it alone. Where it and the record disagree,
this page is the one to fix.

The key words MUST, MUST NOT, SHOULD and MAY are used as in the
[agent manifest spec](agent-manifest.md).

## 1. What the log is

Every event Mendari chains (`audit_events`, and the registry's `hub_events`) is also a leaf of
a Merkle tree, hashed as RFC 9162 hashes one. A **head** is the tree's size and root, signed as
a C2SP checkpoint. A **receipt** is a leaf, a proof that it is in a head, and that head. Two
heads of one log are **consistent** when the smaller tree is a prefix of the larger, which a
consistency proof shows.

An outsider holding only a head, a trust entry and a receipt can check, with no access to the
database:

1. that the leaf is in the tree the head names (inclusion, §6.3);
2. that the head was signed by every key of the trust entry in force at its size (§7.5);
3. that a later head extends every head it saw before (consistency, §6.4; the client state,
   §10.3), so a rewrite, a cut, a fork or a reordering of anything the earlier head covered is
   found;
4. for a decision it asked for, that the answer it received is the one the log committed to
   (§9.3).

An outsider who also holds the leaves (the entry bundles, §8) can check, for every event, that
the leaves form the hash chain with nothing dropped, that time never goes backwards, and that
each organization's leaves link to one another with none skipped (§10.4).

What no one can check from the log alone, and why, is listed in §12.

## 2. Notation

- `u16(n)`, `u32(n)`, `u64(n)`: `n` as 2, 4 or 8 bytes, big-endian, unsigned.
- `framed(b)`: `u32(len(b)) || b`. A framed field longer than its cap (§11) is refused.
- `text(s)`: the UTF-8 bytes of `s`. A text MUST be valid UTF-8 and MUST NOT hold U+0000.
- `H(b)`: SHA-256 of `b`, 32 bytes.
- `hex(b)`: lowercase hexadecimal. `b64(b)`: base64 with padding (RFC 4648 §4). `b64url(b)`:
  base64url with no padding (RFC 4648 §5). A decoder takes only what the encoder writes
  (no whitespace, no other padding, no non-zero trailing bits, no upper-case hex):
  `malformed` otherwise.
- A whole number (a size, an index, a time, a `from`), in a note or in JSON, is written in
  decimal with no sign, leading zero, fraction or exponent, and is at most 2^63 - 1:
  `malformed` otherwise.
- `||`: concatenation. Strings in `"..."` are ASCII.
- `ms(t)`: a leaf's `time` as Unix milliseconds (§7.1).

## 3. Canonical JSON

Mendari hashes JSON in one canonical form (`core/canonical.py`). A verifier needs it for an
event's payload (§4) and an answer (§9.3).

**Every JSON text this page names is parsed by this section's rules**, whether or not it is then
written in canonical form: a receipt, whole or pending, a payload, an answer, `log-keys.json`,
each line of `heads.jsonl` and a recalled list. A text that is not UTF-8, one that starts with a
byte order mark, a member written twice, a lone surrogate, a number outside JSON's grammar or
nesting past the depth below is `malformed` in each. A parser that keeps the last of two members,
as many do, would read one document as another verifier does not.

The canonical text of a JSON text is:

- `null`, `true`, `false` as written.
- A number as the **lexeme** that was received, **verbatim**. A verifier MUST NOT parse a
  number to a machine value and print it again: JSON parsers in JavaScript turn `1.0` into `1`
  and `1e-07` into `1e-7`, and the hash then differs. It keeps each number's lexeme exactly as
  it read it, whatever its form (`1E5`, `1.50`, `-0` and `1e5` are kept as they are), and does
  not check that form. Any lexeme JSON's grammar (RFC 8259 §6) allows is kept; anything else
  (`NaN`, `Infinity`, `+1`, `01`, `.5`) is refused (`malformed`).
- A string as `"`, then each character:
  - `"` as `\"`, `\` as `\\`;
  - U+0008 as `\b`, U+0009 as `\t`, U+000A as `\n`, U+000C as `\f`, U+000D as `\r`;
  - any other character below U+0020, and every character above U+007E, as `\u` and four
    lowercase hex digits of its UTF-16 code unit, a character above U+FFFF as its two
    surrogates each written so;
  - every other character (U+0020 to U+007E) as itself. U+007F is above U+007E, so it is
    `\u007f`.

  then `"`. A lone surrogate in the input is refused (`malformed`).
- An array as `[`, its members' canonical texts joined by `,`, `]`.
- An object as `{`, its members sorted by key, each `key:value` with the key's canonical text,
  joined by `,`, `}`. Keys sort by their Unicode code points (not UTF-16 code units). Two
  members with one key are refused (`malformed`).

Arrays and objects nested more than 256 deep are refused (`malformed`), so that every verifier
refuses the same texts. There is no whitespace anywhere. **The lexeme rule governs.** For every
text Mendari writes, whose numbers are integers in decimal and floats as Python's `repr` writes
them (shortest round trip: `1.0`, `0.1`, `1e-07`, `1.2345678901234568e+17`, `-0.0`), the
canonical text equals the output of Python's `json.dumps(value, sort_keys=True, separators=(",",
":"))` with `ensure_ascii` left true over the values the text holds. For any other text only the
rules above hold. `canonical.json` (§13) holds cases for each rule.

## 4. The chain an event belongs to

The chain predates the log and does not change. Each event has a `seq` (its place, increasing,
with gaps where a transaction rolled back), a `subject` (`decision_id`: a decision's id or
another chain id such as `hold:<id>`), a `kind` (`event`), a `payload` (canonical JSON, §3), a
`time` (`created_at`, the text the chain hashed), and its `prev_hash` and `hash`:

    hash = hex(H(text(prev_hash || US || subject || US || kind || US || payload || US || time)))

where `US` is U+001F and `prev_hash` is the previous event's `hash`, or 64 `0` characters for
the first event. No `subject` or `kind` holds U+001F; the payload is canonical JSON, which
escapes it. A verifier given an event's `prev_hash`, `subject`, `kind`, `payload` and `time`
recomputes `hash` so (`event_hash`, §10.2).

Every payload of every kind but the deployment's (`deployment.recorded`, `input_hash.epoch`,
and the others `DEPLOYMENT_KINDS` lists) has a member `org`: the organization the event is
about, a string, or `null` for a hold over every organization.

**The stream key** of an event is a string computed from its payload and its `subject`, by the
kind of log it is in (the trust entry's `kind`, §7.4):

- **`engine`** (`audit_events`): the payload's `org` member where it is a string; the empty
  string where it is `null` or absent (the deployment's own stream).
- **`registry`** (`hub_events`): the **namespace** the event is about: the payload's
  `namespace` member where it is a string; else the part before the first `/` of its `agent`
  member where that is a string; else the part after `namespace:` of a `subject` that starts
  with `namespace:`; else the empty string (the registry's own stream). A registry payload's
  `org` member (the organization that claims the namespace, or `null`: `hub/registry.py`) is
  **not** its stream key and is never compared with a leaf's `org`.

A verifier computes it from the payload as received (§3: members read, nothing re-written). A
payload that is not an object, or an `engine` payload whose `org` is neither a string nor
`null`, is refused (`malformed`).

## 5. Leaves

A leaf's **entry** is a byte string. Its leaf hash is `H(0x00 || entry)` (§6.1). Every entry
starts with `framed(text(label))`, and the label says what follows. An entry with any other
label, with bytes left over after its last field, or with a field past its cap is refused
(`leaf`).

### 5.1 An event leaf: `mendari.log-leaf/1`

    framed(text("mendari.log-leaf/1"))
    || u64(seq)
    || framed(text(time))
    || framed(text(org))
    || framed(text(subject))
    || framed(text(kind))
    || u64(org_prev)
    || prev_hash_bytes        (32 bytes: the chain's prev_hash, from hex)
    || event_hash_bytes       (32 bytes: the chain's hash, from hex)
    || nonce                  (16 bytes)

- `seq`, `time`, `subject`, `kind`, `prev_hash`, `hash`: the event's, as §4 names them.
  `time` is `YYYY-MM-DDTHH:mm:SS.fff+00:00` (`MM` the month, `mm` the minute; §7.1).
- `org`: the event's stream key (§4, `engine`): the payload's `org` member, or the empty string
  where the payload has none or it is `null`. Every event with one `org` is in that
  organization's **stream**; the empty string is the deployment's own.
- `org_prev`: the index of the previous event leaf of the same stream, or `0` where this is
  the stream's first. Index 0 is the bridge (§5.2), which is in no stream, so `0` is never a
  real predecessor.
- `nonce`: 16 random bytes drawn once for the leaf and kept with it. It makes the leaf hash
  unguessable from the event's fields, so a leaf hash shown as a sibling in someone else's
  proof tells nothing about the event.

An event leaf holds no free text. Its texts are a time, an organization's id, a chain id and
an event kind: ids the store made, never anything a person or an agent wrote. The payload is
not in the leaf; only its hash is, through `event_hash`.

A `decision.created` leaf is 222 bytes with the organization `default`, and 278 at most (an
organization id is at most 63 bytes).

### 5.2 The bridge: `mendari.log-bridge/1`

Leaf 0 of every log is its bridge to the chain before the log:

    framed(text("mendari.log-bridge/1"))
    || framed(text(origin))
    || u64(seq)
    || framed(text(time))
    || head_hash_bytes        (32 bytes)

`seq`, `time` and `head_hash` are those of the chain's last event when the log was opened
(the migration that made it, ADR-0039 point 12), or `0`, the empty string and 32 zero bytes
for an empty chain. `origin` is the log's (§7.1). The first event leaf's `prev_hash` MUST equal
`head_hash`, so the tree extends the chain and every signed daily checkpoint
(`mendari.checkpoint/1`) made before it.

### 5.3 A key leaf: `mendari.log-key-leaf/1`

    framed(text("mendari.log-key-leaf/1"))
    || framed(text(introduction))

where `introduction` is a key's introduction (§7.4), the whole signed note. A key leaf is in no
stream and is not part of the chain: the chain walk (§10.4) goes from one event leaf to the
next event leaf. It sits at index `from - 1`, where `from` is its introduction's.

### 5.4 A registry leaf: `mendari.registry-log-leaf/1`

As §5.1 with this label, for the registry's chain (`hub_events`), and with `org` the event's
stream key as §4 computes it for a `registry` log: the **namespace** the event is about, never
the payload's `org` member. A namespace's stream is every event about it; the empty string is
the registry's own. A version's subject is `<namespace>/<name>@<version>`, and its
`agent.published` payload's `agent` is `<namespace>/<name>`, so its leaf's `org` is the
namespace whether the payload's `org` is `null` or a claiming organization's id.

## 6. The tree

### 6.1 Hashing

As RFC 9162 §2.1.1, with SHA-256. For entries `D[0..n)`:

- `MTH({})` = `H()` (the empty tree never occurs: every log has its bridge);
- `MTH({d})` = `H(0x00 || d)`;
- for `n > 1`, with `k` the largest power of two smaller than `n`:
  `MTH(D[0..n))` = `H(0x01 || MTH(D[0..k)) || MTH(D[k..n)))`.

A **head**'s root is `MTH` of the first `size` entries.

### 6.2 Indices

Leaf indices start at 0 (the bridge) and have no gaps. Event leaves follow in the order of
their `seq`; a key leaf sits where its introduction says (§5.3). `seq` has gaps (a rolled-back
transaction draws one and writes nothing); leaf indices do not.

### 6.3 Inclusion

An inclusion proof for leaf `i` in a tree of `size` is the list of hashes RFC 9162 §2.1.3.1
defines. To verify it against `root`, as RFC 9162 §2.1.3.2:

1. If `i >= size`, fail (`inclusion`).
2. `fn = i`, `sn = size - 1`, `r = leaf_hash`.
3. For each `p` in the proof, in order:
   1. If `sn == 0`, fail.
   2. If `fn` is odd or `fn == sn`: `r = H(0x01 || p || r)`; then, if `fn` is even, shift
      `fn` and `sn` right together until `fn` is odd or `fn == 0`.
      Otherwise: `r = H(0x01 || r || p)`.
   3. Shift `fn` and `sn` right by one.
4. Valid if and only if `sn == 0` and `r == root`.

A proof longer than 63 hashes is refused before step 1 (`too_large`).

### 6.4 Consistency

A consistency proof from `size1` to `size2` (`1 <= size1 <= size2`) is the list RFC 9162
§2.1.4.1 defines. To verify it against `root1` and `root2`, as RFC 9162 §2.1.4.2:

1. If `size1 == size2`: valid if and only if the proof is empty and `root1 == root2`.
2. If `size1 > size2`, or `size1 == 0`, or the proof is empty, or a hash of it is not 32 bytes,
   fail (`consistency`). Without the last, a byte moved from one hash to the next, where the two
   are hashed side by side, would still give `sr == root2`, and another `fr`.
3. If `size1` is a power of two, put `root1` before the proof's first hash.
4. `fn = size1 - 1`, `sn = size2 - 1`. While `fn` is odd, shift `fn` and `sn` right together.
5. `fr = sr =` the proof's first hash.
6. For each `c` after it, in order:
   1. If `sn == 0`, fail.
   2. If `fn` is odd or `fn == sn`: `fr = H(0x01 || c || fr)`, `sr = H(0x01 || c || sr)`;
      then, if `fn` is even, shift `fn` and `sn` right together until `fn` is odd or `fn == 0`.
      Otherwise: `sr = H(0x01 || sr || c)`.
   3. Shift `fn` and `sn` right by one.
7. Valid if and only if `fr == root1`, `sr == root2` and `sn == 0`.

A proof longer than 63 hashes is refused before step 1 (`too_large`).

**What a proof that fails shows.** A proof is not signed: one that fails may only be damaged, cut
or left out, and shows nothing of the two heads, with one exception. Where step 7 is reached with
`sn == 0` and `sr == root2`, and only `fr == root1` fails, the hashes are nodes of `root2`'s own
tree, since they lead to its root, and the first `size1` leaves of that tree have the root `fr`,
not `root1`. Such a proof **shows a fork** (§10.3), and nobody can make one between two heads
that are consistent. Where `size1` is a power of two no proof shows one: `fr` is `root1` itself,
from step 3.

## 7. Heads

A head is a C2SP signed note (`c2sp.org/signed-note`) whose text is a C2SP checkpoint
(`c2sp.org/tlog-checkpoint`).

### 7.1 The text

    <origin>\n
    <size>\n
    <b64(root)>\n
    time <unix milliseconds>\n

and, for the registry only, one more line:

    recalls <b64(recalled-set hash)>\n

- `origin`: the log's name, at most 255 bytes of printable ASCII with no space or `+`, and MUST
  NOT start with `mendari.` (so a head's text and an introduction's, §7.4, never parse as each
  other); longer is `too_large`, whatever it holds, and any other form `malformed`. A deployment's
  is fixed when its log is opened (`<host>/mendari/log` by default, kept in `settings` as
  `log.origin`); a registry's is `<host>/mendari/registry-log`. It never changes for the life of
  the log, whatever the host becomes.
- `size`: decimal, no leading zero, at least 1.
- `root`: 32 bytes.
- `time`: decimal milliseconds since the Unix epoch, no leading zero. A signer MUST set it to
  the latest of: its own clock; `ms(time)` of the newest event leaf the head covers; and the
  `time` of the **previous committed head**, the committed head of greatest `(size, time)`
  (compared by size, then by time). So a head is never before a leaf it covers or a head before
  it, whichever machine's clock was behind.
  - A head of the previous committed head's size (a **heartbeat**: no new leaf) MUST have a
    `time` strictly later than that head's. A signer whose rule above gives it no later time
    signs no heartbeat that turn; two heads of one size and one time are never signed, so
    `(size, time)` names a head.
  - A signer MUST NOT sign a head whose `time` would be more than 300,000 ms after its own
    clock. It **holds**: it builds the tree and signs nothing, and alerts (`log.clock`), until
    its clock is within that bound (§12, a clock that jumped). A head 300,000 ms ahead of its
    signer is still inside the 600,000 ms a verifier allows (§10.3 step 2).
- `recalls`: §10.6. A registry's head MUST have it and an engine's MUST NOT (`malformed`).

No other line, no blank line, nothing after the last `\n`. A text that differs in any of
this is refused (`malformed`). The number of lines is checked first, then each line in its order,
here and in the texts of §7.4. A later format version may add lines; `/1` verifiers refuse
them, so a head never says more than its verifier read.

**`ms(t)`** for a leaf's `time` `t`, which MUST match `YYYY-MM-DDTHH:mm:SS.fff+00:00`, with
the month `MM` 01 to 12, the day `DD` a day of that month (29 February only in a Gregorian leap
year), the hour `HH` 00 to 23, the minute `mm` and the second `SS` 00 to 59, and `fff` three
digits (`time` otherwise): the number of days from 1970-01-01 to that date in the proleptic
Gregorian calendar, times 86,400,000, plus `HH` × 3,600,000, `mm` × 60,000, `SS` × 1,000 and
`fff`. It is exact: a leaf's time has millisecond resolution and is UTC.

**A head is released only once committed.** A signer MUST NOT serve, return, print or export a
head before the row that holds it committed, and MUST serve heads as read back from where they
are kept. A head signed over leaves that lost a race is never seen. A signer MUST commit a
head only where the previous committed head, as the head's write commits, is the one its `time`
was computed from (and its last leaf the one it built on): two signers racing never commit
heads whose times are out of the order of their `(size, time)`.

### 7.2 Signatures

The note is the text, a blank line, and one or more signature lines:

    — <key name> <b64(key_id || signature)>\n

`—` is U+2014 and is followed by one space. The key name is the origin. The signed message is
the text, every byte of it up to and including its last `\n`. A `key_id` is a hint: a line is
matched to a key by name and `key_id`, then its signature is verified with that key. On any
line, a key held or not, the key name is one or more characters, none of them U+0020 or below,
`+` or U+007F, and at least one byte follows the 4 of the `key_id` (`malformed`).

- **Ed25519**: as C2SP signed notes define it. `key_id` is the first 4 bytes of
  `H(text(key name) || 0x0A || 0x01 || public_key)`; a 32-byte public key; a 64-byte signature
  (RFC 8032).
- **ML-DSA-65** (FIPS 204; ADR-0035), a **Mendari-named key type**, outside the type bytes
  C2SP assigns, until C2SP assigns one to ML-DSA-65 and a later version of this page moves to
  it. `key_id` is the first 4 bytes of
  `H(text(key name) || 0x0A || text("mendari-mldsa65") || 0x0A || public_key)`; a 1,952-byte
  public key; a 3,309-byte signature over the same text, with an empty context. A C2SP verifier
  ignores its line as one from a key it does not hold.

At most 4 signature lines; a note of at most 16 KiB (an ML-DSA-65 line is about 4,420
characters).

### 7.3 Keys and their names

A verifier key is written as a string:

- Ed25519, C2SP's verifier key string: `<key name>+<hex(key_id)>+<b64(0x01 || public_key)>`;
- ML-DSA-65: `<key name>+<hex(key_id)>+mendari-mldsa65:<b64(public_key)>`, which no C2SP
  parser reads as one of its types.

A key also has Mendari's id, which names its algorithm (ADR-0035): `ed25519:` or `mldsa65:`
and 16 hex digits of `H(public_key)`.

### 7.4 Trust entries and introductions

A verifier holds, for each origin it trusts, a **trust entry**: the origin, the log's `kind`
(`engine` or `registry`), the tree size from which the entry governs (`from`, 1 for a log's
first entry), and one verifier key per algorithm (two at most). It comes from configuration;
for the hosted service, from the root entry published in its locked store (ADR-0039 point 6);
for a registry, as below. It never comes from a head, and never from an engine's API on first
use.

A log publishes its keys as `mendari.log-keys/1`:

    {"format": "mendari.log-keys/1", "origin": "<origin>", "kind": "engine",
     "root": {"from": 1, "keys": ["<verifier key>", ...]},
     "introductions": ["<note>", ...]}

An **introduction** is a signed note whose text is

    mendari.log-key/1\n
    <origin>\n
    from <size>\n
    <verifier key of the new key>\n
    time <unix milliseconds>\n

It is valid against entry E, the entry in force at size `from - 1`, if and only if `from` is
greater than E's `from`, and the note is accepted (§7.5) against E **and** carries a valid
signature by the new key (proof of possession: `missing_signature` or `signature` otherwise).
The new key's name is the origin, or its text does not parse (`malformed`).
The **entry it makes** is E with `from` set to the introduction's, and the new key in place of
E's key of the same algorithm, or added where E has none of that algorithm. Introductions are
listed in increasing `from`, strictly (`keys`). The **entry in force at size `s`** is the root
entry with every introduction whose `from` is at most `s` applied in order. A verifier holding
a later entry than the root starts from it, and refuses a head of a size below its `from`
(`missing_signature`): it holds no key for that part of the log. A client applies only the
introductions it accepted, and keeps them (§10.3, "Introductions"): once it holds one, the key
it replaced counts for no head at or past its `from`, whatever list a server serves after.

Every introduction is also in the log, as the key leaf (§5.3) at index `from - 1`, byte for
byte as `log-keys.json` lists it, so the first head that covers it is the first the new entry
signs, and a rogue introduction is as public as any head (`keys`, §10.4).

**A registry pinned on first use** holds only its acceptance key (an Ed25519 key, `hub/`). It
serves a **root introduction** of its log, a signed note whose text is

    mendari.log-root/1\n
    <origin>\n
    kind registry\n
    <verifier key>\n
    time <unix milliseconds>\n

with one Ed25519 line by the acceptance key under the key name `<origin>`. A client that holds
that acceptance key takes the log's root entry (`from` 1, that one key) from it. A registry
whose log key ships with the release (`mendari.registry-keys/2`) needs none.

### 7.5 What a signature check requires

A head (or an introduction) is accepted against entry E if and only if:

1. its text parses (§7.1, or §7.4 for an introduction);
2. its origin is E's (`origin`);
3. for **every** key in E there is a signature line whose key name and `key_id` are that
   key's, and its signature verifies over the text;
4. no signature line whose key name and `key_id` are one of E's keys fails to verify.

A head is checked against the entry in force at its size (§7.4). Lines from keys E does not
hold are ignored, as C2SP signed notes require. A missing signature from a key E holds is
`missing_signature`; a bad one is `signature`. Every key of E is looked for first, then every
line of a key of E is verified, so a head with one signature missing and another bad is
`missing_signature`. For an introduction the order is: its text, its `from` (`keys`), its origin,
E's keys, then the new key. So stripping the ML-DSA-65 line from a head whose entry holds an
ML-DSA-65 key makes it fail (no downgrade, ADR-0035 point 3), and a key an introduction replaced
signs nothing a verifier accepts at a size from that introduction's `from` on.

## 8. Tiles, entry bundles and the export

### 8.1 Tiles and entry bundles

The tree is stored and exported as C2SP tiles (`c2sp.org/tlog-tiles`), tile height 8 (256
hashes a tile):

- `tile/<L>/<N>`: the 256 hashes of level `8L` under tile `N`, each 32 bytes, in order;
  `tile/<L>/<N>.p/<W>` a partial tile of `W` hashes (1 to 255).
- `tile/entries/<N>` and `.p/<W>`: the entries of leaves `256N` to `256N + 255`, each as
  `u16(len(entry)) || entry`.
- `<N>` is written in groups of three digits, each but the last prefixed `x`: 1234067 is
  `x001/x234/067`, 5 is `005`.

A full tile never changes. A partial tile is replaced by a wider one or by its full tile; where
tiles are kept in a database, one row holds a tile and its partial forms, overwritten in the
write that widens it, so no superseded partial is kept.

### 8.2 The export

The **export directory** of a site (`backups/log/`, ADR-0039 point 6) holds:

- `tile/...` as above;
- `checkpoint`: the newest exported head, as a note;
- `heads.jsonl`: every exported head, oldest first, one JSON object a line,
  `{"note": "<the note>"}`, appended, never rewritten;
- `log-keys.json`: the `mendari.log-keys/1` document.

An export is written from **one snapshot**: `checkpoint`, the head appended to `heads.jsonl`,
`log-keys.json` and the tiles and bundles behind them are read in one read of the log's
tables, so `log-keys.json` lists every introduction whose key leaf the checkpoint covers. It
MAY also list introductions whose `from` is past the checkpoint's size (**pending**: made,
their key leaf not yet under a head); §10.4 step 6 does not require their key leaf.

Its tiles and bundles are those of **exactly the checkpoint's `size`** leaves: level `L` holds
`size >> 8L` hashes, in full tiles and, where they do not fill the last, one partial of the width
left, under that width's name. The tree may already be larger (a signer that holds builds it and
signs nothing, §7.1), and its tiles wider: the exporter then cuts the last tile of each level and
the last bundle to that width, so an export holds no leaf that no head covers. A wider partial, or
the full tile, does not stand in for the one `size` calls for (`tiles`, §10.4). Any other file
under `tile/`, such as the partial of an earlier export, is neither required nor read.

The **hosted store** (a write-once object store, versioned) holds the same, except that each
head is its own object, `heads/<size as 20 decimal digits>-<time as 20 decimal digits>`,
never overwritten (the objects in name order are `heads.jsonl`), `checkpoint` is replaced
(every version kept), and there are no entry bundles of the whole tree. Each organization's
entries are apart, in **organization bundles**:

- `org/<bundle id>/<N>` and `.p/<W>`: that organization's event leaves numbered from 0 in index
  order, records `256N` to `256N + 255`, each as `u64(index) || u16(len(entry)) || entry`.
- `<bundle id>` is opaque: 32 lowercase hex digits drawn at random for the organization when
  its first bundle is written, kept by the deployment, and told only to that organization's
  members (with its log routes, §9.1's permission). It is never the organization's id, nor
  derived from it.

**Who reads the hosted store.** `tile/` (hashes only), `heads/`, `checkpoint` and
`log-keys.json`, and the root entry the service publishes there (§7.4), are public: anyone
reads them and lists `tile/` and `heads/`. `org/` is not listed to anyone but the deployment's
writer. An organization bundle MUST be readable by its organization only: by read credentials
scoped to its `org/<bundle id>/` prefix, or, where the provider cannot scope a read so, each
object sealed (an AEAD) under a key that only the organization and the deployment hold. Which
of the two is phase 6's, with the provider. A reader who is not the organization learns from
the store the deployment's count (§12), never an organization's entries, its id, or how many
organizations there are.

With the tiles and its own bundles an organization checks every leaf of its stream against
any head (inclusion from the tiles, §6.3), and its walk (§10.5 steps 4 and 5); it does not run
§10.4, which needs every leaf. §10.4 on a hosted log is the operator's, or an auditor's given
every organization's bundles. The store holds entries, never payloads.

## 9. Receipts

### 9.1 `mendari.log-receipt/1`

    {"format": "mendari.log-receipt/1",
     "origin": "<origin>",
     "index": <leaf index>,
     "leaf": "<b64(entry)>",
     "proof": ["<b64(hash)>", ...],
     "head": "<note>",
     "event": {"payload": "<canonical payload>"},     (optional)
     "answer": {"salt": "<b64url(salt)>"}}            (only in an answer, §9.3)

- `head` is a head (§7) whose `size` is greater than `index`; `proof` is the inclusion proof
  of `index` in it.
- `event.payload`, where present, is the event's payload as chained. With it a verifier
  recomputes `event_hash` (§4, using the leaf's `prev_hash`, `subject`, `kind` and `time`). A
  receipt for a decision's `decision.created` carries it; under every PHI mode it holds only
  digests and ids (`record_sha256`, `answer_sha256`, `org`, and `requested_by` where sign-in is
  on or a CDS client asked).
- A receipt is at most 32 KiB.
- `GET /api/log/receipts/{decision_id}` (and `?event=<hex event_hash>` for another event of
  that decision) answers to whoever may read that decision's audit record, its organization's
  (`GET /api/audit/{decision_id}`), which already shows every chained payload.
- **The answers that carry a member `receipt`** (full, or pending, §9.2), each plain JSON:
  `POST /api/agents/{namespace}/{name}/decide`, `POST /api/agents/{namespace}/{name}/fhir/decide`
  and `POST /api/smart/decide`. `POST /fhir/$decide` (a FHIR resource) and CDS Hooks
  (`POST /cds-services/{service_id}`, cards) carry none in the body, whose form their
  standards fix: their callers fetch the receipt (`GET` above) and can check their decision's
  leaf and payload, not the answer (§9.3).

### 9.2 A pending receipt

An answer is never held back for the log (ADR-0039 point 5). Where the leaf is not yet in a
signed head the answer carries:

    {"format": "mendari.log-receipt/1", "status": "pending",
     "origin": "<origin>", "subject": "<decision id>", "event_hash": "<hex>",
     "answer": {"salt": "<b64url(salt)>"},
     "url": "/api/log/receipts/<decision id>"}

`event_hash` is the `hash` of the decision's **committed** `decision.created` event. Where a
retried record met its own earlier commit (ADR-0039 point 5), the try that answers did not
write the event that committed, and its own hash names nothing: the hash is read back from the
committed event, never taken from that try.

`GET` on `url` answers the full receipt once it exists (without `answer`, which Mendari does
not keep), `202` with the same pending body less `answer` before. A caller SHOULD keep the
pending receipt until the full one is checked against it (§10.2, step 5).

A caller that sends `Prefer: wait=<seconds>` (an integer, 1 to 5) gets the full receipt in the
answer when a head covers the leaf within that time, else the pending one.

### 9.3 The answer's commitment

A decision's `decision.created` payload holds `answer_sha256`:

    answer_sha256 = hex(H(framed(text("mendari.answer/1"))
                          || framed(salt)
                          || framed(text(canonical(view)))))

- `salt`: 32 bytes, drawn once for the decision before its record is first tried, and used
  for every try and every rebuild of it. A caller MAY supply it as the request header
  `Mendari-Answer-Salt: <b64url(salt)>`; a value that is not 32 bytes in base64url is refused
  with `400` before anything runs. A salt a caller supplies MUST be 32 bytes from a
  cryptographically secure random source, MUST NOT be used for any other decision, and MUST be
  sent unchanged with every retry of one request under one `Idempotency-Key` (a retry answered
  from the first try's record is checked with the first try's salt). It is sent to the caller
  in the answer's receipt and **kept nowhere** by Mendari.
- `view`: the JSON object `{"decision": D, "outputs": O}`, made from the answer as received:
  - `D`: for `POST /api/agents/{namespace}/{name}/decide`, the answer's object less its
    members `outputs`, `notice`, `receipt` and `replay`; for
    `POST /api/agents/{namespace}/{name}/fhir/decide` and `POST /api/smart/decide`, whose
    answers are `{"decision", "task", "notice", "receipt"}`, the answer's `decision` member.
    `POST /fhir/$decide` and CDS Hooks have no view: they answer FHIR resources and cards, and
    carry no receipt (§9.1). In `D`, the member `release` of every object in the array
    `actions` is removed (a release token is signed on its own, after the record).
  - `O`: the answer's `outputs` member where it has one, else `{}`.
- `canonical`: §3, over the view's members as received, with each number's lexeme kept.

A caller checks its answer by recomputing `answer_sha256` from the bytes it received and the
salt, and comparing it with the payload's (§10.2, step 7). Without the salt, no one can tell
from `answer_sha256` what the answer was. A CDS Hooks answer holds cards and a
`POST /fhir/$decide` answer FHIR resources, not `D`, so their callers cannot check the
commitment; they can check their decision's leaf and payload.

**A replay** (ADR-0037) carries the original decision's receipt and no salt. A caller that
supplied its salt can check the replayed answer only where the replay rebuilt the whole view
(`replay.complete` is `true`); otherwise the answer differs and the check fails `answer`, and
the receipt still proves the decision's leaf and payload.

## 10. Verification

Each algorithm returns valid or one error code (§11). It stops at the first failure (but for
§10.3 step 8, which says so), and runs its checks in the order written, so one input gives one
code.

### 10.1 A head

Given a note, a trust entry and the introductions to apply (a client's accepted ones, §10.3;
a directory's `log-keys.json`, §10.4): parse the note (signature lines after the last `\n\n`;
at least one; `malformed`), then §7.1, then §7.5 against the entry in force at its size with
those introductions. Return `(origin, size, root, time)`.

### 10.2 A receipt

Given a receipt, the trust entry, and, for one's own decision, the answer's bytes and the
pending receipt if kept:

1. The receipt is at most 32 KiB (`too_large`), its JSON parses and its `format` is
   `mendari.log-receipt/1` (`malformed`). If it has a member `status` whose value is
   `pending`, it is not verified: `pending`, before any other check of its members (a pending
   receipt has members §9.1 does not name). Otherwise it has every member §9.1 requires, each
   in its form, and none §9.1 does not name (`malformed`). The form of `origin`, `head` and
   `event.payload` is a JSON string and no more, as is that of a pending receipt's `origin`,
   `subject` and `url`: what they hold is for the steps below.
2. Verify `head` (§10.1). Its origin MUST be the receipt's (`origin`).
3. `index < size` (`inclusion`).
4. Decode `leaf` (§5). It MUST be an event leaf of the label the trust entry's `kind` uses:
   `mendari.log-leaf/1` for `engine`, `mendari.registry-log-leaf/1` for `registry` (`leaf`).
5. If a pending receipt is given: it is at most 32 KiB (`too_large`) and in the form of §9.2,
   with or without `answer` (`malformed`), and the leaf's `subject` and `event_hash` MUST be its
   `subject` and `event_hash` (`event_hash`).
6. If `event` is present: recompute `event_hash` from it and the leaf (§4); it MUST equal the
   leaf's (`event_hash`). The stream key (§4, for the trust entry's `kind`) computed from its
   payload and the leaf's `subject` MUST equal the leaf's `org` (`event_hash`): on an engine's
   log the payload's `org`, `null` or absent read as empty; on a registry's the namespace,
   whatever the payload's `org` is.
7. If an answer is given: `event` MUST be present, the leaf's `kind` MUST be
   `decision.created` (`answer`). The answer MUST have a `D` (§9.3; not JSON, or not an object,
   is `malformed`). Then there MUST be a salt: the one the caller supplied, else the receipt's,
   else the pending receipt's; the leaf's `subject` MUST be the id in `D`; and `answer_sha256`
   recomputed (§9.3) MUST equal the payload's (`answer`).
8. Verify the inclusion proof of `H(0x00 || leaf)` at `index` against `root` (§6.3,
   `inclusion`).
9. Update the client state with the head (§10.3).

### 10.3 The client's state (split view)

A client keeps, for each origin:

- `K`: the last head it accepted (its note);
- `I`: the introductions past its trust entry that it accepted (§7.4), in increasing `from`,
  empty at first. The entry in force at a size, for this client, is its trust entry with `I`
  applied (§7.4), and never with an introduction it did not accept;
- `U`: the heads it accepted that no export it checked covers yet, each as its size and its
  **receipt time** (the client's own clock when it accepted the head, never the head's
  `time`), in the order accepted. Sizes in `U` increase, as do receipt times;
- the evidence of a fork, if any (below).

**Introductions.** A client takes introductions only from a `mendari.log-keys/1` document `L`
that passes §10.4 step 1 against its trust entry (`malformed`, `origin`, `keys`,
`missing_signature`, `signature`). Of `L` it takes only the introductions whose `from` is greater
than its trust entry's, all of them where that entry is the root: those before were signed by
keys it does not trust, and whoever alters `L` can cut or replace them. `I` and what it takes of
`L` MUST agree: the texts of one MUST be a prefix of the texts of the other (`fork`). An
introduction's **text** is what was signed (§7.2). Its signature lines are not compared: anyone
can add a line by another key, or change their order, and the note stays valid (§7.5). Two valid
lists of one origin of which neither is a prefix of the other were signed by the keys in force at
the first place they differ, for two histories: both are kept as evidence. The client then adds
to `I` what `L` has past it, and keeps the notes it holds as they are. Introductions taken stay
taken where the head that came with them is then refused.

It takes `L` from the export at every export check (step 7). Between them it MAY take `L` from the
engine (`GET /api/log/keys`); what it took so is checked against the export's at the next
export check, by the same rule. So an introduction signed with a key that a later introduction
retired is refused (`fork`) by every client that holds the later one, and once a client holds
an introduction, the key it replaced signs nothing that client accepts at or past its `from`
(§7.5).

**Comparing two heads** of one origin:

- Of one size: their roots MUST be equal, and on a registry's log their `recalls` too (`fork`).
  Each is a function of the tree's leaves, so two that differ are two histories.
- Of two sizes: fetch the consistency proof from the smaller to the larger and verify it with
  the roots of both (§6.4). One that shows a fork (§6.4) is `fork`. One that fails in any other
  way is `consistency`, and one of more than 63 hashes `too_large`: the heads are shown to be
  neither one history nor two. The head is refused, the state stays as it was (the introductions
  taken apart), and nothing is evidence: the proof came from the server, unsigned. The same head
  passes with the right proof, so the client SHOULD fetch the proof again. While it fails, the
  client MUST NOT report the log as verified.

Given a new head `N` and the kept state, in this order:

1. If the engine serves `L` with the head, take it (above), whatever its length. Verify `N`
   (§10.1), against the entry in force at `N`'s size as `I` gives it.
2. `N.time` MUST NOT be more than 600,000 ms after the client's clock (`time`). A head refused
   here is not kept and is evidence of nothing; the same head may pass later (§12, a clock that
   jumped).
3. No `K`: keep `N`; append `(N.size, clock)` to `U`.
4. `N.size == K.size`: compare them (above); keep the one with the later `time`. `U` is
   unchanged.
5. `N.size > K.size`: compare them (above). `N.time` MUST NOT be before `K.time` (`time`). Keep
   `N`; append `(N.size, clock)` to `U`.
6. `N.size < K.size`: compare them (above). Keep `K`. A server that answers a smaller head than
   one it signed before is shown, not trusted: the client reports `rolled_back` if `N` is the
   newest head the server offers (`GET /api/log/head`), once until it keeps a larger head. A
   smaller head not shown to be consistent is what the comparison says, not `rolled_back`.

**The export check.** At least once every `T` (3,600,000 ms by default), and before it
reports a log as verified, the client fetches from the export itself (the hosted store, or a
site's published export), never through the engine's API, and from one snapshot of it (§8.2),
`E`, the newest exported head (`checkpoint`), and `L`, its `log-keys.json`, and:

7. Takes `L` (Introductions, above; `fork` where it does not agree with `I`). Verifies `E`
   (§10.1) against the entry in force at `E.size` as `I` now gives it, and its `time` (step 2).
8. Compares `E` with `K` (above), the consistency proof fetched from the engine, and keeps `K` in
   every case. On `fork` it stops. An export behind the client's head is the export's lag: it is
   compared, and is never `rolled_back`. Where the proof fails (`consistency`, `too_large`), `E`
   is not shown to cover anything: step 9 is left out, step 10 is still run, and its code is
   given where it has one, else the proof's. The engine serves the proof to this client alone,
   and could otherwise put `stale_export` off for ever with one that fails.
9. Drops from `U` every entry whose size is at most `E.size`: `E` covers it (every head the
   client accepted is a prefix of `K`, and `E` is consistent with `K`).
10. If an entry of `U` has a receipt time more than `T` before the client's clock:
    `stale_export`, at that entry's size. The operator served the client a head and has not,
    within `T`, exported one that covers it. Only the oldest entry need be compared: `U` is in
    order.

So an operator that keeps one client on a fork past the exported size, and never exports
past the point where the fork starts, is reported within `T` of the first head of that fork,
however many heads the client accepts after it; an honest export that lags the client's newest
head by less than `T` is never reported.

On `fork`, the client keeps as evidence both notes, with the consistency proof that shows the
fork where their sizes differ, or both lists of introductions past its trust entry, and refuses
every later receipt from that origin until a person clears it. Each of these is a proof,
checkable by anyone with the trust entry, that the signer showed two histories, and nobody makes
one without a key the client trusts or trusted: two signed heads of one size that say two things;
two signed heads and a proof that leads to the larger one's root from another smaller tree; two
lists of signed texts. Two notes of different sizes with no such proof are only a suspicion,
until someone recomputes both roots from the tiles.

### 10.4 A whole log, from an export directory alone

Given an export directory (§8.2) and the log's root trust entry, in this order:

1. **Keys.** `log-keys.json` parses, the text of each introduction with it (`malformed`): its
   members are read in the order §7.4 writes them, and a list's items in the list's. Its
   `origin` and `kind` are the entry's (`origin`); its `root` equals the entry, its keys in any
   order (`keys`); its introductions are in increasing `from` (`keys`) and each is valid against
   the entry in force before it (§7.4; `missing_signature`, `signature`), each introduction
   checked whole before the next. Where the verifier's entry has a greater `from` than `root`
   (§7.4, a later entry), `root` need not equal it: the introductions are checked from `root`,
   and then one of them MUST make the verifier's entry, its `from` and its keys (`keys`).
2. **Heads.** `heads.jsonl` parses whole first: one line or more, each ended by `\n` and an
   object with the one member `note` (`malformed`). Then, in its order, each head `j`:
   1. verify it (§10.1);
   2. its size is not smaller than head `j-1`'s (`rolled_back`);
   3. if its size equals head `j-1`'s, its root is the same, and on a registry's log its
      `recalls` (`fork`);
   4. its `time` is not earlier than head `j-1`'s (`time`).

   `checkpoint` MUST be the last of them, byte for byte (`malformed`). `log-keys.json`,
   `heads.jsonl` or `checkpoint` missing is `malformed`.
3. **The last head and the tiles.** The last head's root MUST be `MTH` of the first `size`
   level-0 hashes the tiles hold, and every hash of a tile above level 0 MUST be the one the
   level below gives (`tiles`). The tiles are those of `size` leaves exactly (§8.2): one that is
   missing under its width's name, or of another length, is `tiles`, whatever wider one is there.
4. **Earlier heads.** Each earlier head's root MUST be `MTH` of the first `size` level-0
   hashes of those same tiles, recomputed, not proved (`fork`, at the first such head's size):
   the tiles that give the last head do not give an earlier signed one, so two histories were
   signed.
5. **Entries.** Each level-0 hash MUST be `H(0x00 || entry)` of its entry in the bundles
   (`tiles`, at the first such index; a missing bundle at its first index, and so are bytes left
   over after a bundle's last entry, once its entries hold).
6. **Leaves**, in index order. Leaf 0 MUST be a bridge whose origin is the log's (`bridge`, an
   entry that does not decode included). For every later leaf `i`, in this order:
   1. it is an event leaf or a key leaf (`leaf`);
   2. a key leaf MUST hold, byte for byte, the introduction of `log-keys.json` whose `from`
      is `i + 1` (`keys`);
   3. an event leaf's `prev_hash` MUST equal the `event_hash` of the previous event leaf, or,
      for the first, the bridge's `head_hash` (`chain`): no event was dropped, added or moved
      between two leaves;
   4. its `seq` MUST be greater than the previous event leaf's (`order`);
   5. its `time` MUST be in the form of §7.1 and `ms(time)` not before the previous event
      leaf's (`time`);
   6. its `org_prev` MUST be the index of the last earlier event leaf with its `org`, or `0`
      if there is none (`org_walk`).

   Then every introduction whose `from` is at most the last head's size MUST have its key
   leaf (`keys`). One whose `from` is past it is pending (§8.2): its key leaf is under no head
   yet, and is required once a head covers index `from - 1`.
7. **Heads against leaves.** Each head's `time` MUST NOT be before `ms(time)` of any event
   leaf it covers (`time`, at that head's size).
8. Valid. Report the number of leaves (the bridge and the key leaves among them), of heads, and
   of organizations' streams (never their names, and without the deployment's own).

### 10.5 An organization's events, complete

Given an organization's leaves served with their indices and payloads
(`GET /api/log/stream`), a head that covers the last of them, and an inclusion proof for each
(or the tiles, §8.2), in this order:

1. Verify the head (§10.1).
2. Verify each inclusion (§6.3, `inclusion`); then each entry MUST be an event leaf of the
   label the log's `kind` uses (`leaf`).
3. For each leaf, recompute `event_hash` from its payload (§4); it MUST be the leaf's
   (`event_hash`).
4. Every leaf's `org`, and the stream key (§4, for the log's `kind`) of its payload and
   `subject`, are the organization's, or on a registry's log the namespace's (`org_walk`).
5. Walking back from the last leaf through `org_prev` reaches every leaf served and no other,
   each once, and ends at a leaf whose `org_prev` is `0` or at the first leaf asked for
   (`org_walk`). Every leaf's `org_prev` MUST be less than its own index, so the indices served
   strictly increase. It is reported at the first leaf served whose `org_prev` is not less than
   its index, or is not the index of the leaf served before it, else at the first leaf served.
   Where a first leaf was asked for, none served is `org_walk`, and so is a leaf before it.

This shows that **no event of the organization between its first and last leaf served is
missing**, against any change after the head, and that each leaf's labels are its payload's.
It does not show by itself that the last leaf served is the organization's last at that head:
that is shown once the organization has a later leaf (its `org_prev` must name the last one
served), or by anyone holding all the leaves (§10.4). A decision's events up to a head are its
organization's leaves whose `subject` is the decision's id, from its `decision.created` to the
last leaf so shown.

### 10.6 A registry pull

The registry's log is a log as above (§5.4 leaves). Its head has the `recalls` line:

    recalls = b64(H(framed(text("mendari.recalls/1")) || u32(n)
                    || framed(text(r_1)) || ... || framed(text(r_n))))

where each `r` is `<namespace>/<name>@<version> <hex(event_hash)>`, the version's subject and
the `event_hash` of its `agent.yanked` event, for every `agent.yanked` leaf at an index below
the head's size, sorted by their UTF-8 bytes. A version is recalled at most once and no event
removes a recall, so the set only grows. `agent.yanked` is a public kind: its entry and
payload are served to anyone. `GET /v1/log/recalls?size=<size>` serves:

    {"format": "mendari.registry-recalls/1", "origin": "<origin>", "size": <size>,
     "recalls": [{"version": "<namespace>/<name>@<version>", "index": <leaf index>,
                  "event_hash": "<hex>"}, ...]}

in the order above. A namespace or name is 1 to 63 of `a-z`, `0-9` and `-`, starting with a
letter or digit, and a version is `<n>.<n>.<n>` with an optional `-` or `+` suffix of
`0-9A-Za-z.-`, 64 bytes at most (`hub/registry.py`): anything else, or a version listed twice,
is refused (`malformed`). Anyone holding the public entries and payloads recomputes the list:
each listed index is an `agent.yanked` leaf of that subject and `event_hash`, and every such
leaf below `size` is listed.

Given the client's trust entry for the registry's origin, the client's clock, its maximum head
age (6 hours by default; a site MAY set it lower, to 5 minutes at least), and a version to pull,
in this order:

1. Fetch the newest head; verify it (§10.1).
2. Its `time` is not more than 600,000 ms after the client's clock (`time`; a head refused so
   may pass later, §12, a clock that jumped), and not more than the maximum head age before it
   (`stale`).
3. Update the client state (§10.3). A head smaller than the kept one refuses the pull
   (`rolled_back`), each time and not once: its list could leave out a recall the kept head
   covers.
4. Fetch the recalled list for that head's size (`malformed` as above); its `size` and origin are
   the head's (`recalls`); its hash, over the list in the order served, is the head's `recalls`
   (`recalls`). If the version is in it, the pull is refused (`recalled`), whatever else the
   registry says.
5. Fetch the receipt of the version's `agent.published` event for that head (`GET
   /v1/log/receipts?version=<namespace>/<name>@<version>&size=<size>`). It is in its form (§10.2
   step 1), its `event` MUST be present (`malformed`) and its head MUST be the note of step 1,
   byte for byte (`inclusion`). Verify it (§10.2 steps 2 to 8, with no answer).
6. The leaf's `kind` MUST be `agent.published` and its `subject` the version's; the payload's
   `agent` MUST be `<namespace>/<name>`, its `version` the version, its `archive_sha256` the
   SHA-256 of the archive bytes the client downloaded, and its `digest` the agent digest the
   client computed from them (`artifact`).

The registry signs a head at least once an hour even with no new leaf, so a fresh head always
exists.

## 11. Errors

Each failure is one code. A verifier reports the code and the leaf index or head size where
it applies, never the bytes it was given.

| Code | Meaning |
|---|---|
| `malformed` | Not valid JSON, not a note, a field missing, extra or of the wrong form; a text that is not UTF-8 or holds U+0000; a number lexeme JSON does not allow; a non-canonical number of a head |
| `too_large` | Past a cap of the table below |
| `origin` | An origin the trust entry does not name, or that differs between a receipt and its head |
| `missing_signature` | A key of the entry in force did not sign, or a new key did not sign its introduction |
| `signature` | A signature by a key of the entry in force does not verify |
| `keys` | Keys out of order, a root that is not the trust entry, an introduction with no key leaf, or a key leaf that is not its introduction |
| `leaf` | An entry with an unknown label, left-over bytes or a field past its cap |
| `event_hash` | The event recomputed is not the leaf's; a payload's `org` is not the leaf's; a full receipt names another event than its pending one |
| `answer` | The answer's commitment recomputed is not the payload's |
| `artifact` | A pulled archive is not the one its `agent.published` event names |
| `inclusion` | An index past the head's size, an inclusion proof that does not verify, or a receipt for another head than the one asked for |
| `consistency` | A consistency proof that does not verify and shows no fork (§6.4): the two heads may be consistent, and another proof may show it |
| `fork` | Two histories of one origin, shown: two heads of one size that say two roots (or two `recalls`), a proof that shows a fork (§6.4), or an exported head that is not the tiles' (§10.4); two lists of introductions of which neither's texts are a prefix of the other's (§10.3) |
| `rolled_back` | A head smaller than one the same origin served before |
| `stale_export` | A head the client accepted more than `T` before its clock (by its own receipt time) that no exported head covers |
| `time` | A time that goes backwards, is before a leaf its head covers, is too far ahead of the verifier's clock, or is not in the form |
| `stale` | A head older than the maximum age |
| `bridge` | Leaf 0 is not the log's bridge |
| `chain` | An event leaf's `prev_hash` is not the previous event leaf's `event_hash` |
| `order` | `seq` does not increase |
| `org_walk` | An organization's stream skips or adds a leaf, or holds another organization's |
| `tiles` | Tiles or entry bundles that do not give the head's root |
| `recalls` | The recalled list is not the one the head commits to |
| `recalled` | The version asked for is recalled (not an error of the log) |
| `pending` | A pending receipt (not an error of the log) |

A cap is checked before the form of what it bounds: a text past its cap is `too_large` whatever
it holds, and a list past its cap whatever its members are. The caps of an entry and its texts are
`leaf` (§5), and a proof's is checked when the proof is verified (§6.3, §6.4).

| Cap | Value |
|---|---|
| A framed text in an entry | 255 bytes (`time`, `org`, `subject`, `kind`, `origin`). The longest subject Mendari makes is a registry version's, 192 bytes (63 + 1 + 63 + 1 + 64) |
| An entry | 1,024 bytes; a key leaf 16,448 bytes |
| A proof | 63 hashes |
| A note | 16 KiB; 4 signature lines; 255 bytes of origin |
| A receipt | 32 KiB |
| `mendari.log-keys/1` | 256 KiB; 2 keys an entry; 16 introductions |
| `mendari.registry-recalls/1` | 16 MiB |

## 12. What the log does not prove

- **Who distrusts whom, and what each holds**, is in ADR-0039 point 8. The log proves things
  only to someone who holds something the operator did not make after the fact: an earlier
  head, a receipt, an export on another machine.
- **The deployment's count, at each of an organization's own events.** Every organization of a
  hosted service shares one tree (ADR-0039 point 2). Every receipt's index, every stream leaf's
  index and `org_prev`, and every head served tell an organization how many events the whole
  deployment had chained at that moment; between two of its own events it learns how many all
  the others chained, together. Nothing in `/1` hides it.
- **The payload is not in the leaf.** Proving what an event said needs its payload and its
  `prev_hash` (§4), which only the database, a backup, a receipt or an organization's stream
  holds.
- **An organization's labels, unchecked.** `org`, `subject` and `kind` are given at
  integration. A stream is complete against changes after its head; against a mislabelled
  `org` only for whoever recomputes `event_hash` from payloads (§10.5 does). The deployment's
  own stream (holds over every organization, `input_hash.epoch`, users' records) is not in any
  organization's proof.
- **An answer's commitment needs the caller's salt.** Mendari keeps none; a caller that loses
  it can still prove its decision's leaf is in the log, not what the answer was.
- **The window before integration.** Between an event's commit and its leaf's head (the batch
  interval at a site, the scheduled interval in the hosted service; ADR-0039 point 4) the event
  is only in the chain. Whoever can rewrite the database in that window can rewrite it before
  it is a leaf; a caller holding the pending receipt finds that its event changed (§10.2 step
  5).
- **Heads committed and not yet exported.** The integrator signs only over a head it can tie
  to one outside the database (ADR-0039 point 4): the last it signed itself, while it runs, and
  the newest exported head. Whoever can write the database can delete heads committed since the
  last export, with their leaves and tiles, while no integrator that signed them is running;
  the next integrator then extends the exported head and signs over other leaves. That fork is
  caught only by a client that holds one of the deleted heads (§10.3). In the hosted service,
  until its store is built (ADR-0039 point 6), nothing outside the database holds a head, and
  the scheduled integrator keeps none between runs: there a database writer's rollback of any
  head is caught only by a client holding it.
- **A clock that jumped.** A chained event's time never goes back (`clock.chain_timestamp`):
  where the database's clock jumps forward and returns, every later event carries the jumped
  time forward until real time passes it, so every head covering them would be ahead of every
  verifier's clock, and refused (`time`, §10.3 step 2, §10.6 step 2). The signer holds while a
  head would be more than 300,000 ms ahead of its own clock (§7.1) and alerts (`log.clock`):
  decisions go on, receipts stay pending, the chain and the leaves are as they were, and heads
  resume, covering everything, once real time is within the bound. The outage lasts as long as
  the jump was. Where the signer's own clock ran ahead when it signed, verifiers refuse its
  heads while it is ahead, and once its clock is back the previous head's time is ahead of it:
  it holds as above.
- **The key holder can sign a fork.** The engine holds the log's key. A fork is caught when two
  holders of two heads compare them (§10.3), or when a client compares what it was served with
  the export, at least once every `T`; a fork that is never exported and shown to one party
  only is caught by outside witnesses, which come after this version (ADR-0039 point 13).

## 13. Test vectors

The vectors are in `tests/vectors/log/` (the files and what each covers:
`notes/plans/e5-log-vectors.md`; what each file's `input` and `output` hold: the folder's
`README.md`). Every file is JSON:

    {"format": "mendari.log-vectors/1", "file": "<name>", "cases": [
      {"name": "<what it checks>", "input": {...}, "output": {...}},
      {"name": "<what it checks>", "input": {...}, "error": "<code of §11>", "at": <index or size>}]}

A case with `output` MUST give exactly that output; a case with `error` MUST fail with that
code, at that index or size where it names one, and no other. A negative case also names the
valid case it changes (`from`). A case of `client.json` is a sequence: its `output` lists the
client's state after each step, with the code of a step that gave one. Bytes are `b64`, hashes
`hex` where §4 uses hex and `b64` where a head does, as each case names. An implementation
conforms when it gives every case's output or error.
