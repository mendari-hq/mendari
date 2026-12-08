# ADR-0035: Signatures ready for a post-quantum algorithm

## Status
Proposed (2026-12-07). Nothing is built. The owner decides it. It is built alongside a change
that already moves a format it touches, or when an organization's security review asks for
post-quantum signatures (Decision, point 6).

Drafted on 2026-12-07 from a post-quantum inventory of the repository: a scan for every
primitive, three read-only reviews (key exchange, symmetric crypto, signatures) and a fourth
that checked their claims, plus handshakes run on the pinned images. Two engineers who wrote
none of it then reviewed the draft, one for its facts and one for its design. Their 18
findings (3 High, 7 Medium, 4 Low, 4 Nit, some found by both) are all incorporated below. One
more engineer checked those fixes and found 4 more (1 Medium, 1 Low-Medium, 1 Low, 1 Nit), also
incorporated. It changes no code, table, format or decision.

## Context
A quantum computer large enough to run Shor's algorithm would break RSA, elliptic-curve
Diffie-Hellman, ECDSA and Ed25519; it only weakens AES and SHA-2. No such computer is public.
The danger differs by use:

- **Key exchange is urgent**, because traffic recorded today can be decrypted later.
- **A signature is not.** It can be forged only once such a computer exists, so only a
  signature that must still prove something then is at risk.

Measured on 2026-12-07:

- **Key exchange is already hybrid post-quantum.** Every TLS stack Mendari runs offers
  `X25519MLKEM768` (X25519 with ML-KEM-768) first, and nothing in the code or configuration
  restricts the groups, ciphers or verification:
  - The engine's image (`python:3.12-slim`, pinned) links OpenSSL 3.5.7. Its default context
    completed a TLS 1.3 handshake with a server that accepted only `X25519MLKEM768`.
  - The proxy (`nginx:1.30.8-alpine`, pinned) is built with OpenSSL 3.5.9.
    `deploy/site/proxy.conf` sets no `ssl_ecdh_curve`. A client offering the default groups
    negotiated `X25519MLKEM768`, and clients offering only X25519 or only P-256 still
    connected.
  - The Postgres driver bundles its own OpenSSL: `psycopg-binary` 3.3.6's Linux wheel carries
    3.5.8.
  - The hub site's requests to the registry API run on Node. Node 24.5 is the first 24.x with
    OpenSSL 3.5; 24.0 to 24.4 carry 3.0, which has no ML-KEM. Node 24.22.1 negotiated
    `X25519MLKEM768` by default. Vercel terminates the site's inbound TLS itself.
- **Stored data needs nothing.** PHI and session rows are sealed with AES-256-GCM:
  - `core/phi.py` accepts only 32-byte keys.
  - `core/session_seal.py` derives its keys with HKDF-SHA-256.
  - MACs and pseudonyms are HMAC-SHA-256.
  - Nothing encrypts to a public key.
- **Every signature Mendari makes is Ed25519, with the algorithm fixed in code:**

  | System | Signed in | How long it must prove something | A released verifier given one more field |
  |---|---|---|---|
  | Audit checkpoint (engine) | `core/checkpoint.py`, once a day by a scheduled job | as long as the chain; copies are kept elsewhere | ignores it: reads only `_FIELDS` (`:107`) |
  | Audit checkpoint (registry) | `hub/checkpoint.py`, when its operator runs `mendari registry checkpoint` | as long as the chain | refuses it: exact field set (`:65`) |
  | Agent archive | `hub/archive.py` | as long as the archive can be pulled | ignores an extra key in its signature member, but refuses any `algorithm` but `Ed25519` (`:239`) and any extra member (`:258`) |
  | Registry acceptance | `hub/acceptance.py` | as long as the archive is pulled | refuses it: exact field set (`:91`) |
  | Recall | `hub/yank.py` | as long as the recall is shown; clients re-check it (`hub/client.py:752`), and the 600 s window bounds only its submission | refuses it: exact field set (`:138`) |
  | Publisher evaluation | `hub/evaluations.py` | as long as the evaluation is shown | refuses it: `extra="forbid"`; `signature` capped at 200 characters (`:234`) |
  | Site records and key proof | `hub/site_signing.py`, `hub/sites.py` | 30 days (a ticket) and the key's life | refuses it: `extra="forbid"`; PEM capped at 2,000 bytes (`sites.py:52`), proof at 200 (`server/registry_routes.py:124`) |

  The size limits matter. Measured with pyca/cryptography 51.0.1 (which provides ML-DSA):

  | ML-DSA-65 item | Size |
  |---|---|
  | Signature | 3,309 bytes (4,412 characters in base64) |
  | Public key in PEM | 2,726 bytes |
  | Raw public key | 1,952 bytes (2,604 characters in base64) |

  That is too large for every cap above except the store's author key
  (`server/store_routes.py:137`, 4,096 bytes). The raw public keys of the checkpoint and the
  shipped registry key list are refused unless they are 32 bytes (`core/checkpoint.py:68-76`,
  loaded the same way by `hub/acceptance.py:144-150`).

  Key ids are `ed25519:` and 16 hex characters. Three patterns accept only that
  (`hub/evaluations.py:158`, `hub/site_signing.py:70`, and `server/hub_routes.py:69`, which
  reads an error message). Three places build or strip the prefix (`core/checkpoint.py:82`,
  `hub/archive.py:121`, `hub/site_signing.py:194`). The shipped registry key
  (`hub/registry_keys.json`) is Ed25519.

  Trust in a signer's key is pinned on first use: per organization in `store_pins`
  (`core/agent_store.py:1505-1540`) and per machine in the client's pin file
  (`hub/client.py:135`).
- **External standards fix the rest.** SMART Backend Services and CDS Hooks assertions are
  `RS384` or `ES384`, which RFC 7523 and the SMART profile define, and they live for minutes.
  OIDC id_tokens are signed by the identity provider. The installer's trial certificate is
  P-256 and lasts 90 days, because browsers accept no post-quantum certificate yet. Release
  signing belongs to Sigstore. Mendari chooses none of these algorithms.

## Decision
1. **Nothing changes now.** Key exchange and stored data are already as safe as the platform
   allows. A signature migration on its own would cost format changes and a mark raise
   (ADR-0028), and would let no agent do anything new, against a risk with no public sign of
   arriving soon.
2. **The first post-quantum signature is ML-DSA-65, beside Ed25519, never instead of it.** A
   signed record carries both, over the same bytes. ML-DSA signs with the record's `format`
   string as its FIPS 204 context. Bytes that carry no format, such as a site key's proof
   (`hub/sites.py:96`), get a fixed label of their own (for example `mendari-site-key-v1`). A
   signature made for one format can never be passed off as another's. The library is pyca/cryptography: Mendari writes no cryptography of its own.
3. **What a verifier requires comes from the trusted key, never from the record:**
   - **A trust entry names the algorithms.** A shipped registry key list, a namespace pin or a
     checkpoint's published key holds one key per algorithm.
   - **Every key in the entry must sign.** A verifier requires a valid signature from each
     key in the entry, and checks each against the key the entry holds, never one the record
     names.
   - **No downgrade.** An entry that holds an ML-DSA key never accepts an Ed25519-only record
     dated D or later (below), so removing the ML-DSA signature from such a record makes it
     fail.
   - **A pinned key gains its ML-DSA key in a signed statement.** The pinned Ed25519 key signs
     a key-introduction statement for its ML-DSA key. Pinning on first use protects nothing
     once a large quantum computer exists, so every introduction is made before then.
   - **When Ed25519-only records stop being accepted.** From the day D a signer's entry gains
     its ML-DSA key, that signer's Ed25519-only records dated D or later are refused. Records
     dated before D stay Ed25519-only.
   - **A record's date counts only where something unforgeable binds it.** Once Ed25519 can
     be forged, an attacker can backdate a forged record to before D, so a date inside the
     record proves nothing on its own. It counts only where a hybrid signature binds it:
     - **Audit checkpoints:** the first hybrid checkpoint covers every earlier one, because its
       head is a hash that chains back over everything before it.
     - **Archives:** an archive carries no date, so it is covered by its registry acceptance,
       once that acceptance is hybrid.
     - **Everything else:** an entry with an ML-DSA key accepts no Ed25519-only record.
4. **Each signed format, when it next moves for any reason, gains room for the second
   signature:**
   - **Released verifiers' fields stay.** A list of signatures, each naming its `algorithm`,
     goes beside the existing Ed25519 fields, which stay as they are while any released
     verifier reads them. Only a new format version carries the list alone.
   - **Key ids name their algorithm** (`ed25519:…`, `mldsa65:…`), and each place listed in
     the context that reads or builds one accepts both.
   - **Caps fit ML-DSA-65.** Each cap still holds, so a body stays bounded:

     | Item | Cap |
     |---|---|
     | Signature in base64 | about 4,500 characters |
     | PEM public key | about 3,000 bytes |
     | Raw public key in base64 (the checkpoint's key, `registry_keys.json`) | about 2,700 characters |

   - **The pins (`store_pins` and the machine's pin file) gain an algorithm per key**, with
     the policy of point 3. This changes a table's stored values, so it raises the engine's
     mark, with a migration (ADR-0028).
5. **The order follows what must last, and what a released verifier tolerates:**
   1. **The engine's audit checkpoints**, the only long-lived proof Mendari keeps. The second
      signature goes inside the stored statement (`checkpoint_statements.statement`, a JSON
      text), so no column changes. Released engines ignore the extra key. Whether the pin
      records the new key as compatible is decided in the build's design review.
   2. **Archive signatures**, as an extra key in the signature member, which released clients
      ignore. Here the publisher, not the deployment, holds the key.
   3. **The registry's keys**, through a new shipped key list (`mendari.registry-keys/2`)
      holding both keys.
   4. **The formats whose released verifiers refuse an extra field:** registry checkpoints
      (`mendari.registry-checkpoint/2`), acceptances, recalls, evaluations and site records.
      Each needs a new format version, and clients upgraded before a hybrid one is published,
      so each waits for a change that already makes one. The registry stores no checkpoint, so
      its new format touches no table.
   5. **Store author keys.** Their request fits an ML-DSA key (4,096 bytes), but the store
      accepts only an Ed25519 key (`core/agent_store.py:860`). They take an ML-DSA key once
      the pins carry an algorithm per key (point 4).
6. **When it is built.** It is built when a change already moves a format it touches, or when
   an organization's security review asks for post-quantum signatures, whichever comes first.
   It is built as ADR-0028 requires, test first, with a design review before any code.
   Verifiers come before signers: every verifier accepts the two-signature form before any
   signer makes one.
7. **Key exchange stays the platform's.** The pinned images give the hybrid group by default.
   - **No overrides.** Nothing may set a group list, a cipher list, or a `GODEBUG` or
     `OPENSSL_CONF` override that drops it.
   - **OpenSSL stays at 3.5 or later** whenever an image is bumped.
   - **The hub site runs Node 24, as its CI does** (`hub/package.json`, `engines`: `24.x`).
     Vercel builds on the latest 24.x, whose OpenSSL 3.5 gives the same default to the site's
     requests to the registry.

## Consequences
- No release, table or format changes because of this record. The hub site's build declares
  the Node major its CI already tests, instead of whatever the platform defaults to.
- A future change to a signed format costs a little more design: the signatures list, the key
  id patterns, the caps and the trust rule above. In exchange, it later avoids a second mark
  raise.
- Until a system's step is built, its signatures stay Ed25519. That matters only if a large
  quantum computer appears while a record still has to prove something. The audit checkpoints
  are exposed longest, which is why they come first.

## Alternatives considered
- **Move every signature to ML-DSA now.** Rejected. Released versions refuse:
  - an archive whose `algorithm` is not `Ed25519`;
  - an extra field in registry checkpoints, acceptances, recalls, evaluations and site
    records.

  Every pull and every site would break until all deployments upgraded, for no present
  threat.
- **ML-DSA alone, without Ed25519.** Rejected for the transition. A hybrid keeps today's
  assurance if a young algorithm or its implementation fails.
- **Let a verifier's version decide whether ML-DSA is required.** Rejected (point 3). A record
  stripped of its ML-DSA signature would look like one from a signer that never had an ML-DSA
  key, and be accepted.
- **SLH-DSA for the checkpoints.** Rejected for now. Its signatures are 7 to 30 KB and slow to
  make, while the engine's checkpoint is signed by a daily scheduled job and ML-DSA-65 fits.
  This can be revisited for a long-lived root key if one is ever introduced.
- **Pin `X25519MLKEM768` in the proxy's configuration.** Rejected. It is already the default,
  and naming it would make nginx refuse to start on an image without it, which turns a
  regression into an outage instead of a fallback to X25519.
- **Node `>=24` for the hub site.** Rejected. Vercel would build on the newest major (26 today)
  rather than the 24 that CI tests, and 24.0 to 24.4 carry OpenSSL 3.0.
