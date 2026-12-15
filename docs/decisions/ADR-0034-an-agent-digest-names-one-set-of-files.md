# ADR-0034: An agent digest names one set of files

## Status
Accepted (by the owner on 2026-12-06, after two independent design reviews); amended where
building it departed, each amendment listed with the words accepted ("What building it
found")

Drafted on 2026-12-06 from the survey of PR #433 (its W6, the digest's framing), for the
engineering program (`notes/engineering.md`). ADR-0032 stays reserved for the provider layer.

Built on 2026-12-06, test first, in two parts, one for each release, each its own branch and
pull request: 0.3.2's (`adr/0034-count`: point 4, point 5's refusal where a version comes in,
point 2's count), merged and released alone; then 0.3.3's (`adr/0034-refuse-nul`, on top of it:
points 1 to 3 and 6), merged once 0.3.2 is released and every database counted (Migration).
Where building it departed from the text below, the text says what was built, and "What
building it found" says what and why, with the words accepted. Line numbers stay those of the
commits the record measured.

The first draft gave every agent a new name: a framing of its own (`sha256-v2:`), the former
digest read only where it could stop an agent, both stores' marks moved, archives at
`mendari-agent/2`, and every approval given again. Two engineers who wrote none of it reviewed it
before any code, each measuring with prototypes of their own (`survey/adr/review-0034/` and
`survey/adr/review/`, in the lead's working notes outside the repository): 1 Critical, 5 High,
8 Medium, 5 Low, 2 Nit — all 21 findings incorporated below; "What the reviews found" says how
each was. The Critical one changed the decision. A collision needs a NUL byte inside a file the
digest covers, and no agent measured holds one; renaming every agent to close a door only such a
file opens would have cost every organization its approvals, every decision held across the
upgrade its actions, and a rollback a database restore. This record keeps every digest and
refuses the byte.

Line numbers are those of `main` at 8ac2ca50, the commit the survey read. The revision measured on
4c39222c (PR #433, merged since), where `_digest` is unchanged line for line, with the prototypes
and outputs of `survey/adr/revise-0034/` (`nul_census.py`, `refuse_nul.py`, the whole suite run
with the refusal in a copy of the tree, and three of the reviewers' scripts run again:
`hybrid_review.out`, `held_across_rename.out`, `migration_contention.out`), beside the first
draft's (`survey/adr/`: `two_manifests.py`, `registry_accepts.py`, `store_cache.py`,
`bench_digest.py`, `prop_framing.py`, `migration_cost.py`) and the survey's
(`survey/bugs-config/digest_collision.py`).

It ships in two releases. Neither changes a table, an event kind, a payload key, a closed
vocabulary or a format, so neither moves a mark (ADR-0028), and each is taken back by deploying
the release before it:

- **0.3.2, first:** the keys that let two organizations' or two versions' records meet (point 4),
  the refusal where a version comes in (point 5), and the read-only count of the versions held
  already (point 2).
- **0.3.3, once the hosted stores and registry are counted** (Migration, step 2): the refusal
  wherever a digest is computed (point 1), and what follows for a version held already (points 2
  and 3).

It changes no rule of policy and no agent's digest. For an agent none of whose covered files
holds a NUL byte (every agent measured) nothing changes: its name, its approvals, its holds, its
evidence and the actions asked on its decisions stay as they are. An agent one of whose covered
files holds one no longer loads, so it decides nothing. Nothing here lets an agent do alone what
it could not; what it stops is a second set of files automating under the approval of the first.

## Context

- **The framing.** `_digest` (`core/agent.py:575-604`, called by `load_agent` at `:369` and by
  `agent_digest`, `:570-572`) walks the agent's root in `Path` order (`:584`: part by part, each
  part by code point), takes each covered file's SHA-256 (`:595`, the hash every later read of the
  file is checked against, `:1128`), and hashes, file after file, its relative path in UTF-8
  (`:600`), a NUL byte, its content and a NUL byte, into one SHA-256 written `sha256:<hex>`. The
  covered files are every file under the root but hidden entries and `__pycache__` (`:50-51`;
  `_excluded`, `:1035-1037`), the top-level `evals/` and any `DECISION_CARD.md` (`_attestation`,
  `:1160-1165`). Every tag from v0.1.0 to v0.3.1 has this framing; this record calls it framing 1.
  A path holds no NUL byte (spec §3.2, `docs/spec/agent-manifest.md:154`; no filesystem allows
  one), but a content can, so the stream does not say where a file ends: `a\0x\0b\0y\0` is both
  `{a: "x", b: "y"}` and `{a: "x\0b\0y"}`, and both digest to `sha256:938fbc10…`. A path that is
  not UTF-8 (a Linux filesystem holds one; macOS's APFS will not create one: `OSError` 92,
  measured) raises a bare `UnicodeEncodeError` at `:600`.
- **Every collision puts a NUL byte inside a covered file.** If no covered file of a set holds a
  NUL byte, every NUL byte of its stream is a separator: split at them, the stream gives back the
  set's paths and contents in order. So over such sets framing 1 has a left inverse, and two of
  them with one name are two inputs to SHA-256 with one output. It follows that every other set
  with a NUL-free agent's stream (a partner: the agent's own bytes cut again, one of its files
  joined to the next or one of its contents standing as a path) holds a NUL byte. Measured with
  Hypothesis (`refuse_nul.py`, 3,000 examples each; paths of one to three parts, contents with
  framing-like runs mixed in): the left inverse held (4.0 s), every partner held a NUL byte
  (4.2 s), and no two NUL-free sets shared a stream (7.8 s).
- **Whoever writes both sets can give any two agents P and Q one name.** V1 is P with a first
  file `A.bin` = `x\0` + S(Q) + `zz.bin\0q`, and V2 is Q with `A.bin` = `x` and a last file
  `zz.bin` = `q\0` + S(P) less its last byte, where S is framing 1's stream. It needs the first
  name to sort before every path of P and Q, and the last after every one: `A.bin` does not sort
  before `1.json` (every character from `!` to `@` sorts before `A`), nor `zz.bin` after `é.md`,
  so an author picks names that do. Both V1 and V2 hold a NUL byte (measured).
- **What the agents measured hold.** No covered file of any agent in the tree holds a NUL byte:
  seven roots (the demo agent, the template `src/mendari/templates/base`, the three fixture agents,
  the two mini agents), 59 covered files, on 4c39222c (`nul_census.py`). Nor does any file under
  `agents/` or `src/mendari/templates/` in the nine release tags (v0.1.0rc1 to v0.3.1, 18 files
  each). This machine's two databases (`var/mendari.db`, `var/readme-audit.db`, read from copies)
  hold no store version. The hosted stores and registry were not read: their URLs are the
  owner's (Migration, step 2, counts them). The spec names every kind of file an agent has: YAML,
  JSON, JSON Lines, and the UTF-8 text the card reads, `CHANGELOG.md` (§2's table,
  `docs/spec/agent-manifest.md:29-40`; §3.2, `:176-181`). None is binary, and a NUL byte in a YAML
  or JSON file is refused already when the file is read (measured: the YAML reader's
  `unacceptable character #x0000`; `json`'s `Invalid control character`, `Extra data` or
  `Expecting value`, by where it sits). It sits unrefused only in a file nothing parses, or in
  `CHANGELOG.md`.
- **Four reproductions,** measured on 8ac2ca50 and run again on 4c39222c
  (`revise-0034/reproductions_at_4c39222c.out`):
  1. The survey's: two file sets, one digest (`sha256:c3869458…`). Their Decision Cards differ
     (`FDA cleared` is only in the second), and an organization's store keeps the first and
     refuses the second as the version it holds already. The first holds a NUL byte (in
     `BUILD.txt`, which takes in the second's `CHANGELOG.md`); the second holds none. They are an
     agent and one of its partners.
  2. One approval, two agents (`two_manifests.py`, from the `actions-mini` fixture): V1 (0.1.0,
     auto threshold 0.99) and V2 (0.2.0, 0.6) load as agents pulled from a registry, with one
     digest (`sha256:d7384ca0…`). The organization's registry approval of V1 is in force for V2
     (`registry_approval`, keyed by organization, agent id and digest,
     `core/audit/_governance.py:259-270`), and one input is `HUMAN_REVIEW` under V1 and `AUTO`
     under V2. A governance approval at risk level 2 or 3 (`active_approval`, `:272-281`) has the
     same key. V1's `A.bin` and V2's `zz.bin` hold the NUL bytes.
  3. The registry takes both (`registry_accepts.py`). `RegistryStore.publish` refuses only a
     version it holds already (`hub/registry.py:1233-1238`), so `site-a/inbox` 0.1.0 and 0.2.0
     (auto thresholds 0.99 and 0.6) were published, signed by one key, with one digest
     (`sha256:5d4d1d30…`). A puller's registry approval, keyed as in 2, covers both, and a site's
     evidence is grouped by site, digest, configuration and consent (`hub/sites.py:845`), so their
     reports pool.
  4. One organization served another's agent (`store_cache.py`). `acme` uploads V1 (`acme/inbox`),
     `evil` uploads V2 (`evil/inbox`, auto threshold 0.6), one digest (`sha256:f81ad0d5…`). Once
     `evil`'s version is loaded, `AgentStore.load("acme", digest)` returns `evil`'s agent object:
     the store's cache keys an uploaded version by its digest alone (`core/agent_store.py:777`).
- **What reads a digest as identity,** every site, with those the first draft missed: holds
  (`hold_for`, `_governance.py:154-163`, asked by `cli.py:240`, `mcp.py:299` and
  `server/serving.py:547`, and shown by the committee packet, `core/packet.py:355-358`);
  governance and registry approvals (above), and their separation of duties
  (`refuse_own_version`, `server/governance_routes.py:83-95`, through `AgentStore.authors`,
  `core/agent_store.py:1156-1175`); the action gate (`core/decision.py:649-656`: a decision made
  under another digest asks as `agent_changed`); the workflow-run cap
  (`core/workflow_runs.py:178`); the bounded engine and the bundled-agent check
  (`core/origin.py:114-122`, `core/reference.py:63`, `core/agent.py:509`); the store (one version
  per organization and digest, a withdrawn one included, `agent_store.py:586-593`; an archive's
  expected digest, `:429`; a loaded version's check, `:794`; a job's target,
  `evals/store_jobs.py:294-301, 801-810`; a promotion's reports, `agent_store.py:1226-1236`); an
  archive and a pull (`hub/archive.py:292-298`; `hub/client.py:519-524, 531`); a recall
  (`client.py:726`); the registry (its review status, by version then digest,
  `hub/registry.py:1967-1983`; a publisher's evaluation, `hub/evaluations.py:488`; site tickets
  and their evidence, `hub/sites.py:265-282, 665, 690-705, 845`; a correction's target,
  `hub/site_reports.py:355-378`); a written round's run (`core/written.py:320`); monitoring
  (`evals/monitoring.py:196, 212, 262`); a card's benchmark (`core/card.py:244`); the committee
  packet's evidence of this version (`core/packet.py:812-814, 1201-1203, 1306-1308`); a ranking's
  current entries (`evals/ranking.py:129`); the CLI's site run and registry checks
  (`cli.py:2667, 3027`). Everything else records a digest. Each site compares two names
  that `_digest` computed; this record changes none of them.
- **Nothing here is a mark's business.** The pins (`tests/pins/`, ADR-0028) hold tables, kinds,
  keys and the closed vocabularies a reader branches on (`tests/support/writer_pin.py:150-200`),
  and the form `^sha256:[0-9a-f]{64}$` is assumed by the hold route
  (`server/governance_routes.py:64`), the break-glass hold (`cli.py:1600`), shared records
  (`evals/share.py:65`) and the committee packet's schema (`core/packet.py:1660`). A refusal
  changes none of them.

## Decision

1. **A covered file holds no NUL byte, and its path is UTF-8.** `_digest` refuses an agent one of
   whose covered files holds a NUL byte, or whose path is not UTF-8, as an `AgentValidationError`
   naming the file (`<path>: holds a NUL byte`; `<path, escaped>: its path is not UTF-8`, in place
   of the bare `UnicodeEncodeError`). The check reads the bytes `_digest` already holds. The
   framing stays, and so does every digest of an agent that loads.
   - Every digest the engine computes of an agent passes through `_digest`, so the refusal holds
     wherever one is computed: an agent from disk (`load_agent`, `:369`); `agent_digest`
     (`:570-572`), so a bundled agent's check (`core/reference.py:63`); a store's upload, copy
     and edit, and a pull into a store (`_prepare`, `agent_store.py:228-251`, which loads the
     files of every new version, `:368` and `:418`; `admit_pulled`, `:451-505`, admits through
     it); a stored version (`AgentStore.load`, `:794`); a publish (`hub/registry.py:1196`, which
     extracts); an archive extracted (`hub/archive.py:292`); a pull, cached or fetched
     (`hub/client.py:519-524, 530`). No other code computes one (measured by grep: `_digest`
     alone hashes the stream, and `agent_digest` is called only at `agent_store.py:1431` and
     `core/reference.py:63`). The one framing-1 hash taken past the refusal is the count of
     point 2, and a structural test keeps it the one (Test plan, 2).
   - **Why it is enough.** Every collision of framing 1 puts a NUL byte in a covered file
     (Context), and no agent that loads has one, so two agents that load with one name are two
     inputs to SHA-256 with one output. A NUL-free agent's partners all hold one and do not load:
     the agent keeps its name.
   - A file the digest does not cover (in the top-level `evals/`, a `DECISION_CARD.md`, a hidden
     entry) may hold one: it names nothing.

2. **A version held already that holds one is counted, then refused.**
   - `mendari store verify` (`cli.py:3519-3526`; `AgentStore.verify`, `agent_store.py:1406-1439`)
     lists, beside the integrity it checks, each version a covered file of which holds a NUL byte
     (organization, agent id, version, digest and the file's path) and each approval in force
     under one of those digests. It hashes a version's files in framing 1 as it does today
     (`:1431`), past the refusal, so such a version is listed and never reported corrupt: `ok`,
     and the exit status, stay about integrity alone. It reads only.
   - `mendari registry verify` (`cli.py:2292-2326`; `RegistryStore.verify`,
     `hub/registry.py:1734`, which reads every archive already) lists each version whose archive
     holds one in a covered file.
   - Both ship in 0.3.2, so the count is made with them before 0.3.3 refuses anything.
   - Under 0.3.3 such a version does not load. A promoted one is left out of what its
     organization serves and logged with why (`promoted_versions`, `server/app.py:885-901`, as
     for any version that no longer loads), and the System view's Agents check names it when the
     organization is the operator's, whose view it is (ADR-0008; `server/system.py:1128-1140`,
     which names today only an agent from disk that did not load); another organization's is
     named by the log and listed by `store verify`. A job on it fails
     (`evals/store_jobs.py:294-301`), and its promotion is refused (`agent_store.py:1222`). Its
     row stays, chained and listed.
   - The registry refuses such a publish (`hub/registry.py:1196, 1209-1212`: the extracted agent
     `does not load`), and `_not_genuine` (`:548-584`), which verifies a held archive without
     extracting it, refuses one too, so none is counter-signed when a namespace's claim is
     approved (`:881-886`). A version listed before stays served as it is; a client on 0.3.3
     refuses it when it extracts it, with nothing cached, and a cached copy when it loads it
     (`hub/client.py:519-524, 530`). The registry's key is pinned before either (`:516-518`).

3. **An approval given to a version that holds one is revoked.** An approval names an
   organization, an agent id and a digest, never the bytes approved (`_governance.py:43-53`,
   `:203-212`). After the count, each approval `store verify` lists is revoked through the routes
   that revoke one today: `DELETE /api/governance/{approval_id}`
   (`server/governance_routes.py:144-155`, chaining `governance.revoked`) and
   `DELETE /api/registry-approvals/{approval_id}` (`:209-221`, chaining
   `registry_agent.revoked`). The version it was given to no longer loads, and its name may also
   be a partner's that has no NUL byte and does load, which would then automate under an approval
   nobody gave it. An agent from disk that holds one is named by the System view once 0.3.3
   refuses it, and an approval of it is revoked the same way. An approval of a NUL-free version
   carries on: no other agent that loads has its name.

4. **Keys meet only inside one organization and one version** (0.3.2). Whatever a digest names,
   these keys should never have let two organizations' or two versions' records meet:
   - The store's load cache keys every version by digest and organization (`agent_store.py:777`,
     where an uploaded version is keyed by its digest alone and a pulled one by both); `_forget`
     (`:835-841`) already drops every organization's copy of a digest.
   - The registry's ticket groups (`agent_tickets`, `hub/sites.py:845`) and site evidence
     groups (`hub/site_evidence.py`, `group_of`), a site's live result (`live_result`,
     `:265-282`, asked at `:696-703`) and a correction's target (`hub/site_reports.py:355-378`,
     asked at `hub/sites.py:693-695`, compared at `:363`) key on the version (namespace, name,
     version) beside the digest. Tickets and reports hold the version already
     (`hub/sites.py:133-150`, `hub/site_reports.py:51-65`): no table changes.
   - For a version whose digest is its own (every one without a collision) no answer changes.

5. **Two releases; no mark, no format.**
   - 0.3.2 refuses a covered NUL byte where a version comes in: in `_prepare`, so a store's upload,
     copy and edit and a pull into a store; and in `RegistryStore.publish`, before it extracts.
     The PHI check keeps running first (`agent_store.py:415-417`), so an upload refused for PHI
     today is refused for PHI still (`tests/test_phi_detect.py:325-343` at 4c39222c: a UTF-16
     file without a mark holds NUL bytes, and is refused as `PhiRejected`). With point 4 and the
     count of point 2, that is the whole of 0.3.2.
   - 0.3.3 moves the refusal into `_digest` (point 1), with points 2 and 3.
   - Neither changes a table, an event kind, a payload key or a closed vocabulary, so the pins
     pass under the marks as they are, `mendari-engine/3` and `mendari-registry/2`. Archives stay
     `mendari-agent/1`, and a digest `^sha256:[0-9a-f]{64}$`. 0.3.0 to 0.3.3 run side by side on
     one database and compute one name for every agent, so they agree on every hold, approval,
     recall, action, workflow run, job, promotion, ticket and evaluation. Taking a release back is
     deploying the one before.

6. **The spec and the threat model say it.** Spec §11 (`docs/spec/agent-manifest.md:1071-1081`)
   states framing 1 exactly: the covered files; their order, by path part, each part by code
   point; for each, its path in UTF-8, `0x00`, its content, `0x00`; one SHA-256, written
   `sha256:` and 64 lowercase hex digits. It states that a covered file holds no NUL byte and its
   path is UTF-8, without which the digest would not name one set of files, and it carries these
   vectors (`revise-0034/vectors.out`):

   ```
   agent.yaml = "id: example/one\n"
     sha256:cfbd27d73e8e769fb7b65edd4c3d23b6143d75093f11d19651362fbd5192239b
   a = "x", b = "y"
     sha256:938fbc10036622392fd65d18a55d15b7e80ee4a3583ca4fadda2d0c1f04efbe4
   a = "x\0b\0y"   (refused: a covered file holds a NUL byte)
     sha256:938fbc10036622392fd65d18a55d15b7e80ee4a3583ca4fadda2d0c1f04efbe4
   a-b = "1", a/b = "2"   (a/b first: the order compares part by part)
     sha256:fd53579792634227e992feb1f0f9a1e41c273de8b2ebadac1c8ec2f8267288e6
   the demo agent at 8ac2ca50 and at 4c39222c
     sha256:6e3212db17ed3e7da91283a86bb4fd3163fb82788a2f7d4798b29cf79d52c629
   ```

   §3.2 (`:144-175`) carries the rule beside the other file rules. `spec_version` stays `"0.4"`,
   as PR #430 (0.3.1) added MUST rules at `"0.4"`: every agent measured keeps loading. The threat
   model's T2, T12, E3 and E12 (`docs/security/threat-model.md:77, 84, 142, 150`) cite the
   refusal, and a row of its own says: two file sets with one digest; the refusal; what stays
   (below).

### How a digest written before stays verifiable

- Nothing is rewritten and no name changes: the chain and every checkpoint signed before verify
  as they do, and every record names what it named.
- Among agents that load, a name names one set of files, so a record naming one names it.
- For a version that holds a NUL byte, its name alone does not say which set a record meant, and
  nothing can now; its store row's list (each file's SHA-256, checked as the file is read,
  `agent_store.py:761`; the row chained by `version_sha256`, `core/audit/_verify.py:409-419`
  and `:495-501`) or its archive's signed list says which bytes were held.

### Threat model

- **Who can plant the bytes.** Only the author of both file sets: for any two agents, the
  construction's V1 carries a file with a NUL byte that holds the whole of V2's stream (Context).
  A publisher on a registry; a vendor whose files an organization uploads; an author who uploads
  to two organizations. Nobody else: the partners of an agent someone else wrote are its own
  bytes cut again, and an outsider chooses where to cut, never a byte.
- **What that author gains on 0.3.1.** Automation nobody approved: an approval of V1 lets V2
  automate (measured for a registry approval, which a pulled agent needs at any risk level; a
  governance approval at risk level 2 or 3 has the same key). Two versions on a registry under one
  name: one registry approval for both, their site evidence pooled. Its version served to another
  organization, if that one uploads V1 (measured). And records whose digest, in spec §11's words,
  "identifies the exact behaviour that produced it" for two behaviours. Not the registry's review,
  which is keyed by version, nor a bundled agent's engine, since no bundled agent is the author's.
  What gives it away: a file of bytes carrying another agent's text, and two cards that differ.
- **After.** No two agents that load share a name unless SHA-256 has a collision: V1 and V2 both
  hold a NUL byte and neither loads, and a NUL-free agent's partners all hold one. 0.3.2 refuses
  them where they come in, and keys the cache and the registry's evidence so that a name shared
  before reaches across no organization and no version.
- **What stays.**
  - A site on 0.3.1 or before keeps the flaw, as with any fix; the count says whether a version
    that could use it is held anywhere.
  - An approval given before the upgrade to a set with a NUL byte that the engine no longer holds
    (an agent from disk since replaced, a cached pull since replaced) carries over to a partner
    without one: an approval holds no bytes, so nothing can tell. Replacing an agent's files on
    disk is T2 already (`docs/security/threat-model.md:77`). In an organization's store it cannot
    arise: the store refuses a version whose name it holds, a withdrawn one included
    (`agent_store.py:586-593`), and every version pulled into it is one of its rows.
  - An author who publishes a new version and asks for its approval: the process working as
    meant. Someone who can write the database (T12): a store row stays chained, as now.

## What it costs

- **Hashing.** The scan reads the bytes `_digest` holds already. CPU time, medians
  (`refuse_nul.py`, at load average 4.7 to 5.5; `_digest` of the last two rows from the first
  draft's `bench_digest.py`, at 6.0 to 6.4):

  | Agent (files, bytes hashed) | `_digest` | The scan | Share |
  |---|---|---|---|
  | The demo agent (11, 235,332) | 1.428 ms | 0.0070 ms | 0.49% |
  | 2,000 files of 1 KiB, `MAX_FILES` (2,000, 2,046,996) | 109.4 ms | 0.328 ms | 0.30% |
  | Ten files, nine of 10 MiB (10, 94,371,860) | 374.1 ms | 2.14 ms | 0.57% |

- **For an agent with no NUL byte: nothing.** It keeps its name, so nothing lapses or waits:
  approvals, holds, recalls, evidence (a draft's reports, a written round's run, a card's
  benchmark, monitoring's window), workflow runs and jobs. Measured on the demo agent with the
  second review's `held_across_rename.py`, run again: a decision waiting for review, its two
  actions released by the review, answers `released`, `confirmed` when each is asked again under
  the same name; under a new name each would have been `blocked`, `agent_changed`, the cost the
  first draft put on every decision held across the upgrade.
- **For an agent with one.** It no longer loads, so it is not served; its approvals are revoked;
  its author removes the byte and uploads or publishes a new version (a new version number
  changes `agent.yaml`, so the name). A registry version that holds one stays listed and is
  refused by every client on 0.3.3.
- **Binary files.** No covered file may be one in which a NUL byte occurs: an image, a model's
  weights, UTF-16 or UTF-32 text. No file the spec names is one; "Not decided here" keeps the way
  to allow one.
- **Code.** A few lines in `_digest`; the intake check of 0.3.2 in `_prepare` and
  `RegistryStore.publish` (removed in 0.3.3, when `_digest` refuses); the listings of
  `AgentStore.verify` and `RegistryStore.verify`; `_not_genuine`'s check; the System view's;
  point 4's cache key and three queries' version terms; spec §3.2 and §11; the threat model. No
  module, table, kind, key, route or format is added.
- **The suite.** Measured in a copy of 4c39222c with the refusal in `_digest` behind an
  environment variable (`revise-0034/tree/`; `patched_suite.out`, `rerun_on.out`,
  `rerun_off.out`), the default selection (not `browser`, `slow` or `older`) on SQLite: 9,417
  passed, 1,769 skipped, and 13 failed, each because the copy had no git checkout
  (`git ls-files` exits 128), the same 13 with the refusal off. With the copy made a git repository, those 13 and the 819 tests of the five modules that
  cannot be collected without one ran with the refusal on and off alike: 831 passed, and
  `tests/test_dco.py` failed both ways, since it looks for this repository's first commit. No test
  the suite runs puts a NUL byte in a covered file of an agent it expects to load.
- **Older releases.** No mark moves, so 0.3.1 joins the releases at this tree's mark:
  `AT_THIS_MARK` (`tests/test_older_releases.py:80-84`) becomes 0.3.0 and 0.3.1, and the
  harness's releases gain 0.3.1 (`tests/support/older.py`). The harness runs an older release's
  commands (`older_command`, `:417-433`) but serves no registry of this tree over HTTP: one
  fixture is added, so that an older client pulls, publishes and opens site tickets against it.

## Migration

1. **Deploy 0.3.2.** Nothing migrates. A new version that holds a covered NUL byte is refused
   where it comes in; the cache and the registry's evidence are keyed as point 4 says.
2. **Count, read-only, with 0.3.2.** `mendari store verify` against each engine's database and
   `mendari registry verify` against the registry's. On this machine: no store version in either
   database, and no agent root holding one. The hosted ones need the owner's database URLs, which
   this record did not have; they hold synthetic data only, so the count is the whole step.
3. **If it lists any.** Each organization and publisher is told what is listed; each approval
   listed is revoked (point 3); the author removes the byte and uploads or publishes a new
   version. Whether the registry recalls a listed version is decided then (Not decided here).
4. **Deploy 0.3.3.** Nothing migrates. A version listed in step 2 stops being served, and the
   server's log names it with why (the System view too, for the operator's organization's own);
   an agent from disk that holds one does not load, named there as now.
5. **Back.** Deploying 0.3.2 serves such a version again; a revocation stays revoked.

## Test plan

1. **Properties and vectors** (`tests/test_agent_digest.py`, Hypothesis). The left inverse over
   sets with no covered NUL byte (paths of one to three parts, any UTF-8 but `/` and NUL; contents
   with framing-like runs mixed in); every set that shares a NUL-free set's stream holds one (a
   file joined to the next; a content standing as a path); the construction for any P and Q, both
   sides holding one. The prototypes held 3,000 examples each in 4.0 s, 4.2 s and 7.8 s
   (`refuse_nul.py`). Spec §11's vectors, and v0.3.1's digests of the demo and fixture agents:
   no name changes.
2. **The refusal at every entry**, naming the file: an agent from disk; a store's upload, copy and
   edit and a pull into a store; a publish; an archive extracted; a pull fetched and a pull cached
   (a copy a release up to 0.3.1 cached). A store row written past the API, as 0.3.1 admits one,
   loads nowhere: it is left out of what is served, named by the server's log and, for the
   operator's organization, by the System view, refused as a job's target and a promotion, and
   listed by `store verify` with `ok` true. `_not_genuine` refuses
   one. A file in `evals/` that holds one is accepted. A path that is not UTF-8 is refused, naming
   it, on Linux in CI (macOS will not create one). The PHI check still answers first for an upload
   that holds both. A structural test (AST) holds framing 1 taken past the refusal to its callers,
   `_digest` and `AgentStore.verify`, so that no new path computes a digest past it.
3. **The reproductions, as regressions.** The survey's pair: the partner with the NUL byte
   refused, the other keeping its name. `two_manifests.py`'s V1 and V2 refused, naming `A.bin` and
   `zz.bin`, so no approval of one reaches the other. The registry refusing both of
   `registry_accepts.py`'s publishes. Two organizations' rows with one digest (written past the
   API) each served its own version from the cache. Two versions' tickets with one digest grouped,
   counted live and corrected apart (point 4).
4. **Older releases** (`-m older`, with 0.3.1 at this tree's mark). *Note, 2026-12-15:* the latest
   release alone runs now (ADR-0028's note), so (a), (c) and (d) are held with it, and (b), with the
   refused publish of (c), on versions made here as 0.3.1 admitted them (`tests/test_nul_bytes.py`).
   - (a) A version 0.3.1 admitted with no NUL byte is served here under its name; its author
     approves it on neither route (first review, F1); a job here and a report 0.3.1 made both
     count toward its promotion (F2); `store verify` reports it `ok` (F3). An author's benchmark
     and monitoring's window stay the agent's own, on an agent 0.3.1 served from disk (second
     review, F8).
   - (b) A version 0.3.1 admitted with one is refused here and listed by `store verify` with its
     approvals; 0.3.1 serves it again once it is the release deployed.
   - (c) A registry of this tree, served over HTTP to 0.3.1: 0.3.1 pulls a version with the digest
     this tree computes; this tree's registry refuses 0.3.1's publish of a version with one; a site
     ticket 0.3.1 opens is reported and corrected here (first review, F4).
   - (d) A hold set by either release holds on the other, by the one name both compute (second
     review, F3).
5. **The pin is unchanged**, under the same marks (`tests/test_writer_pin.py`).
6. **No new instrument.** No module and no parser is added, so the fuzz inventory
   (`tests/test_fuzz_core_parsers.py:471-479`) and the code measured by mutation are unchanged.

## Consequences

- The digest of an agent that loads names one set of files, as spec §11 says it does, and every
  digest written before keeps its meaning: no record, approval, hold, recall, piece of evidence or
  held action changes.
- No covered file of an agent holds a NUL byte, so an agent decides with no file in which one
  occurs: an image, a model's weights, UTF-16 text.
- A version that holds one stops being served when 0.3.3 is deployed, after the count has said
  whether there are any.
- A digest is still computed from every byte, never from a list of paths and hashes; nothing here
  needs one.
- 0.3.0 to 0.3.3 share one mark, and each is taken back by a deploy.

## What the reviews found

Two engineers who wrote none of the first draft reviewed it before any code: the first
(`review-0034/`) for what the rename would do to the records, people and releases it touched, the
second (`review/`) for what it would cost and whether it was needed. Neither found a way the first
draft let an agent automate where it did not. They made 10 and 11 findings; every one is
incorporated, and those that only a rename could cause no longer arise, each held by a test.

- **A rename was not needed (Critical; second review, F1).** The reviewer kept framing 1 for every
  set with no NUL byte and named a set with one in a branch of its own (its stream starts with
  `0x00`, as no framing-1 stream does), so that no NUL-free agent changes name; asked first for a
  count of covered files that hold one, and, if there are none and no binary file is wanted, for
  the byte to be refused instead; either way for the approvals whose approved bytes held one to
  be revoked, and for a hold to be recorded under both names or the version refused. Done: the
  count found none in the tree, the releases or this machine's stores (Context; the hosted ones
  are Migration, step 2); no file the spec names is binary; so the record refuses the byte
  (point 1), revokes the approvals under a refused name (point 3), and renames nothing, so a hold
  keeps one name. The branch is kept, reproduced, under "Not decided here".
- **Separation of duties failed open (High; first review, F1).** Renamed, a version's new name
  found no author (`AgentStore.authors` walks rows by the name they hold), so
  `refuse_own_version` let a version's author approve it
  (`review-0034/test_sod_across_framing.py`). No name changes; Test plan 4(a) holds it across
  0.3.1 and this tree.
- **Evidence ran backwards (High; first review, F2).** Renamed, a job on a draft made before
  failed (`evals/store_jobs.py:801-810`), and a report made before promoted where a new one could
  not (`agent_store.py:1226-1236`). No name changes; Test plan 4(a).
- **Every comparison site, and a structural test (High; second review, F2).** Context now lists
  every site that reads a digest as identity, with those the first draft missed (a job's target,
  an archive's expected digest, a publisher's evaluation, the committee packet's evidence and hold
  display, a ranking, the CLI's checks, a correction's target). The reviewer's test would have
  held every comparison to one helper that knew both names; no comparison changes here, so it
  would hold nothing. What can go wrong now is a digest computed past the refusal, and the
  structural test of Test plan 2 holds that instead.
- **Which name a newer engine sends (High; second review, F3).** The first draft did not say which
  name a 0.4.0 engine sends where a registry, a site or an older reader expects one, nor how a
  hold set under one name meets an agent known by the other. Every release now computes and sends
  the one name (point 5); Test plan 4(c) and 4(d).
- **The rename's real costs were not measured (High; second review, F4).** Held actions, workflow
  runs, jobs, approvals and benchmarks across the upgrade, and a step to drain them before it.
  Measured now: an action released by a review is `confirmed` when asked again under the same
  name, and would be `agent_changed` under a new one (What it costs). Nothing is renamed, so
  nothing needs draining.
- **`store verify` would have called every version corrupt (Medium; first review, F3).** Point 2:
  it hashes as today, lists a version that holds a NUL byte apart, and `ok` stays integrity.
- **Missed sites (Medium; first review, F4).** `admit`'s expected digest (`agent_store.py:429`),
  site tickets across releases, publishers' evaluations (`hub/evaluations.py:488`), the committee
  packet's hold display (`core/packet.py:355-358`). Listed in Context; none changes; Test plan
  4(c).
- **The pin (Medium; first review, F5; second review, F5).** The first draft held the framing in
  the pin through a vocabulary of a value's scheme over the keys that name a digest; the first
  review found the pin cannot hold such a vocabulary, the second questioned the keys. No key, kind
  or vocabulary changes now, so the pin has nothing new to hold; Test plan 5.
- **Ship the safe part now (Medium; first review, F6; second review, F6).** The cache key and
  evidence keyed on the version as 0.3.2, with `live_result` and a correction's target, and,
  optionally, a refusal at upload and publish. Adopted, all of it: points 4 and 5.
- **`hold_for` and a module to measure (Medium; second review, F7).** The first draft changed
  `hold_for` and its three callers (`cli.py:240`, `mcp.py:299`, `server/serving.py:547`) apart,
  and put identity in a new module, `core/digest.py`, that the mutation job would have to
  measure. No caller changes and no module is added; Test plan 6.
- **Author attestations (Medium; second review, F8).** A card's benchmark and monitoring's window
  would have stopped being the agent's at the rename; the reviewer asked for the former digest to
  count for them. No name changes, so each stays its agent's; Test plan 4(a).
- **The migration's lock (Low; first review, F7).** The `deployments` column's `ALTER TABLE` waits
  behind a reader: run again on `mendari-pg-test` (`review-0034/migration_contention.py`,
  Postgres 16.16, 1,000 decisions), it committed at 2.015 s behind a reader of 2 s, with a read
  queued 1.716 s behind it, and ran out of `MIGRATION_LOCK_WAIT_S` at 5.024 s behind one of 7 s,
  the read queued 4.719 s (3.3 ms when nothing held the table). The reviewer asked to drop the
  column. No migration and no column now.
- **Traps (Low; first review, F8).** `FORMAT` against the formats `verify` reads
  (`hub/archive.py:58, 236`), and `hold_for`'s three callers. Neither changes.
- **What the irreversible step hid (Low; first review, F9).** `migrate --check` should have listed
  what lapses; the System view should name a version left out; and the first draft's Migration
  step 3 was wrong: a deployment is recorded at a disk agent's first use, once per process
  (`server/serving.py:492-515`), not at start, and never for a store version. No step is
  irreversible now; the count lists, before 0.3.3 is deployed, what it will refuse (Migration,
  step 2), and the System view names a version left out (point 2).
- **Gaps in the test plan (Low; second review, F9).** The fuzz inventory (unchanged: no parser is
  added, Test plan 6); a driver for an older client against this tree's registry (added, Test
  plan 4(c)); `AT_THIS_MARK` empty under a new mark (it becomes 0.3.0 and 0.3.1); a path that is
  not UTF-8, which macOS cannot make (Test plan 2, on Linux); a store written at mark 3 (the
  stores stay at mark 3: Test plan 4(a) and 4(b)).
- **Four formats widened at `/1` (Low; second review, F10).** Shared records, the committee
  packet's schema, the hold route and the break-glass hold would have taken a second form under
  the same version. No form changes now.
- **Figures (Nit; first review, F10; second review, F11).** "About 270 lines in 51 modules"
  undercounted: the first review counted 453 lines in 61 modules
  (`review-0034/digest_lines.txt`). The per-file hash is at `:595`, not `:592`. The tree holds
  seven agent roots, not six (the template `base` was missed). The construction's sort condition
  is now stated (Context). A pull pins the registry's key before it reads its cache
  (`hub/client.py:516-518`). The digest leaves out the top-level `evals/` only. A cached pull is
  checked against the registry's name of the version, not its signed list
  (`hub/client.py:519-524`); with the refusal, that name binds one set of files. And the first
  draft's column is gone with its migration.

## What building it found

- **The evidence that pools reports is `group_of`** (`hub/site_evidence.py`), keyed by digest,
  configuration and consent. The record named the tickets' groups (`hub/sites.py:845`), which
  only count tickets; the reports of two versions with one digest pooled in `group_of`. Both key
  on the version now (point 4), and the regression publishes the triage fixture at 1.1.0 and
  1.2.0 with one digest, reports one, opens a ticket for the other on the same dataset, and is
  refused a correction of the second that supersedes the first's report
  (`tests/test_digest_collisions.py`). With point 4 taken out, both of that file's tests fail as
  the reproductions did: the second ticket is refused as the first's live result, and, with the
  cache keying an uploaded version by its digest alone, `clinic-a` is served `clinic-b`'s agent.
- **One definition of the covered files.** The store kept its own copy of the digest's rule
  (`_kept`, `core/agent_store.py:115-121`). `digest_covers` (`core/agent.py`) is now the one the
  store, the registry's refusal and both counts read, beside `nul_byte_files` (the covered files
  that hold a NUL byte, in the digest's order) and `nul_byte_problem` (the refusal's words:
  `<path>: holds a NUL byte`, then what to do).
- **Which approvals the count lists.** "Each approval in force under one of those digests": a
  governance approval neither revoked nor expired and a registry approval not revoked, in any
  organization, whatever agent id it names. An approval names no bytes, so the count cannot tell
  which set of files it was given to; the operator tells each organization (Migration, step 3).
  A version listed names the first covered file that holds a NUL byte, in the digest's order:
  the file the refusal names.
- **The registry's count reads each archive's files without its signature**
  (`archive.files_in`, over `_read`, the reader `archive.verify` uses, with its limits), so a
  version whose key was revoked since is counted too; an archive that does not read is left to
  `verify`'s own checks. No parser is added (Test plan 6). The listing is printed after the
  chain's lines, whether the chain verifies or not, and changes no exit status.
- **The registry's refusal reads only the covered files.** An archive also carries the files the
  digest leaves out (`archive.build` carries `evals/` and a `DECISION_CARD.md`), and one of those
  may hold a NUL byte: it is published, and never counted.
- **The registry's count is asked for.** Reading the files of every archive costs what
  extracting every archive in memory costs, and `RegistryStore.verify` is also the first step of
  a checkpoint and of a counter-signature (`checkpoint`, `countersign`), which say nothing of it.
  So the listing is made only when asked (`verify(nul_bytes=True)`), which `mendari registry
  verify` does; those two read no archive's files for it (`tests/test_nul_bytes.py`).
- **Every word of the registry's listing is escaped.** An agent's id, its version, its digest and
  the file's path are the database's, read from rows a writer of the database may have set, so
  the command prints each as the rest of the command line prints a registry's words
  (`_printable`): a row changed to hold a terminal's escape sequence breaks the chain (exit 1)
  and is listed with the sequence escaped, never sent to the terminal.
- **The property that the engine hashes framing 1's stream compares with the covered files.**
  It drew a set of one top-level file named `evals` (`{"evals": b""}`), which every release
  leaves out as it leaves out the folder (`_attestation` reads a path's first part, 0.1.2's as
  this tree's): the engine was right and the property was not. The set is held as an example,
  and `tests/test_agent_digest.py` names the `evals` left out, a file or a folder, and one that
  is covered (`b/evals`).
- **Where the text above was changed in place**, with the words the owner accepted:
  - The paragraph after Status said "Nothing here is built."; the paragraph that follows it
    says how it was built.
  - Point 4's second item said "The registry's site evidence groups (`hub/sites.py:845`), a
    site's live result [...]": the groups at `hub/sites.py:845` are the tickets', and the
    evidence's are `group_of`'s (the first item of this list). Both key on the version.
  - 0.3.3's: point 2's fourth item said "and the System view's Agents check names it
    (`server/system.py:1128-1140`, [...])", Test plan 2 "named by the System view", and
    Migration step 4 "and the System view names it": the view is the operator's organization's,
    so another organization's version is named by the server's log and `store verify` (below).
    Test plan 2 said "(a cached copy edited to hold one)" and Test plan 4(a) "its card's
    benchmark and monitoring's window stay its own (second review, F8)": below, each with why.

0.3.3's part:

- **One function computes framing 1, `framing_1`** (`core/agent.py`): the digest, with the first
  covered file that holds a NUL byte, in the digest's order (`Framed.held`). `_digest` refuses on
  it; the count of point 2 (`AgentStore.verify`) reads past it, so a version listed is never
  called corrupt. The structural test (`tests/test_nul_bytes.py`) holds every reference to
  `framing_1` (a call, an alias, an import, its name as text) to those two, and every NUL-framed
  `update(b"\0")` to `framing_1` itself. A path that is not UTF-8 has no stream to hash, so
  `framing_1` refuses it, naming it with its bytes escaped; a stored version's paths are UTF-8
  (`_check_path`, and JSON), so the count never meets one.
- **0.3.2's refusals where a version comes in are the load's now.** `_prepare` and
  `RegistryStore.publish` checked the files before loading them; with point 1 the load refuses,
  so those checks are gone (point 5 moves the refusal) and the words are those of any agent that
  does not load there: `the agent does not load: notes/build.txt: holds a NUL byte, ...`. The PHI
  check still answers an upload first. `nul_byte_files` stays for `_not_genuine` and the
  registry's count, which read an archive without extracting it.
- **A load's words name no folder of the server's** (`without_folder`, `core/agent.py`). The
  refusal comes before the manifest names the agent, so the error is labelled by the folder the
  files were written to: a scratch folder of the server's, which an upload's, a publish's and a
  publisher evaluation's answer, and a job's error, then carried (and a job keeps 300
  characters, which the folder's path took most of). A missing manifest named it too, as it had
  since the store and the registry were built. Wherever the engine or the registry loads files
  it wrote to a folder of its own (`_load` in `core/agent_store.py`, the registry's publish, and
  `_archived` in `hub/evaluations.py`), the words are the problems alone, and a problem that names
  the folder says `the agent's folder` (`tests/test_nul_bytes.py`). An error labelled by the
  manifest's id is as it was.
- **The System view names a promoted version left out by its agent id**: "1 promoted store
  version did not load and is not served: clinic-a/clinical-review." What was left out is read
  with what is served, in one entry of the promoted versions' cache (`Promoted`,
  `server/serving.py`), kept only when no promotion came while it was read; a record of its own,
  written whenever a read ended, let a read that a promotion overtook name an agent served since
  (`tests/test_nul_bytes.py`, the race). The view is the operator's organization's (ADR-0008) and
  names what that organization is served; another organization's version is named to its own
  people nowhere in the console, so the server's log says, for each left out, its digest, its
  organization, its agent id and why (the load's words, where it said only the error's class),
  and `store verify` lists every one. The check says so ("the server's log says why, and
  `mendari store verify` names the file of one that holds a NUL byte"), and it names every
  problem it finds, an agent from disk that did not load, a promoted version left out and a
  recall, each with what to do, where it named the first.
- **The cached pull of Test plan 2 is a copy a release up to 0.3.1 cached** of a version a
  registry up to 0.3.1 accepted (the pull run with the refusal taken out), not a cached copy
  edited. It is the copy a site holds, and it has the registry's name for its version, so the
  refusal alone stops it: as it loads, with nothing fetched again. An edited copy has another
  name, so with the refusal taken out it would be fetched again (`hub/client.py:519-524`), not
  served, and would show less.
- **Test plan 4 runs 0.3.1 beside this tree** (`tests/test_older_digest.py`). 0.3.1 joins the
  pinned releases at `mendari-engine/3`, so `AT_THIS_MARK` holds 0.3.0 and 0.3.1 and the
  scenarios of `tests/test_older_releases.py` run it too. The driver gained the steps an
  organization's store and a registry need, on 0.3.1's own API (`admit`, `admit_pulled`,
  `evaluate`, `promote`, `served`, `approve`, `ticket`); `served_registry` serves this tree's
  registry over HTTP from a thread of the test, for 0.3.1's client, with both its stores open
  before the thread starts and closed after it stops, so that a step that fails leaves nothing
  running (`tests/test_older_harness.py`, in the default suite); and an older command, an older
  server and this tree's commands take settings of their own (`MENDARI_AGENTS_PATH`). Scenario
  (d) serves both releases one copy of the demo agent 0.3.1 bundles, under an id of its own, from
  disk: compared on each release's own bundled copy, the two names agree only while no file of
  the demo agent changes here (measured: with a line added to this tree's manifest, that
  comparison fails and this one holds).
- **F8 is held on an agent from disk.** A store version's card shows no benchmark uploaded with
  it (`card_of`: the store keeps none, LP-20e), and a store version records no deployment
  (`server/serving.py:492-515`), so neither attestation exists for one. 0.3.1 measures a copy
  of the triage fixture, and its server serves the copy from disk and decides; this tree's
  monitoring compares that benchmark with the providers 0.3.1's server recorded and starts its
  window where that server started, as 0.3.1's monitoring does, and this tree's card shows the
  benchmark as the agent's.
- **The spec names the demo agent's vector by what it is**: "the demo agent
  mendari/portal-message-agent 0.3.0, as Mendari 0.3.0 and 0.3.1 bundle it", where point 6's
  block names the commits measured ("the demo agent at 8ac2ca50 and at 4c39222c"): a reader of
  the spec has the releases, not this repository's history. `tests/test_agent_digest.py` holds
  the spec's block to the vectors it checks, and that line to the demo agent's manifest.
- **The spec says which `evals` the digest leaves out**: every file whose path's first part is
  `evals`, the top-level folder or a top-level file of that name. "The top-level `evals/`" left
  the file to the reader; 0.3.2's property drew it (above).
- **A path that is not UTF-8 is named with each character escaped once** (`_shown_in_path`): a
  byte that is not UTF-8 as `\xff`, a backslash of the name's own doubled, and a character that
  does not print as Python escapes it; escaping the whole name again when it held one of those
  doubled every escape. Its words are checked on every platform; the file itself is made only on
  Linux.
- **Measured.** With the refusal taken out of `_digest`, 4(b) and 4(c) fail as 0.3.1 behaves:
  the version is served, the System view says nothing of it, it loads, and the registry
  publishes a version that holds one. Each scenario of Test plan 4 runs in 2 to 4 s; the
  older-release suite, 53 runs on SQLite and Postgres, in about a minute (load 5, 2 workers).

## Not decided here

- **Whether an agent may hold a binary file the digest covers.** If one is ever wanted, the second
  review's branch names it without renaming any other agent: framing 1 for a set none of whose
  covered files holds a NUL byte, and, for one that does, `sha256:` and the SHA-256 of `0x00`,
  `mendari.agent-digest/2`, `0x00`, u32(n), then for each file, in the order of its path's UTF-8
  bytes, u32(length of the path), the path and the SHA-256 of its content (u32: four bytes,
  big-endian). No framing-1 stream starts with `0x00`, since a path is never empty, so the two
  never meet; over every set the encoding has a left inverse; its three properties held 3,000
  examples each, in 4.0 s, 4.1 s and 4.2 s, and the construction's V1 and V2 got two names
  (`revise-0034/hybrid_review.py`, run again). It renames only a version that holds a NUL byte,
  so a hold on such a version would need recording under both names (second review, F1).
- **Whether the registry recalls a listed version that holds one.** A recall stops it on every
  release, 0.3.1 included. Decided with the count (Migration, step 3).
- **The hosted count.** Migration, step 2.

## Alternatives considered

- **The first draft: a new framing for every agent** (`sha256-v2:` over a tagged, length-prefixed
  list of paths and content hashes; the former digest read only where it could stop an agent;
  both marks moved; `mendari-agent/2`). It names one set of files with no rule about content.
  Rejected on what the reviews measured it would cost: every approval given again; an action
  released before the upgrade blocked when asked after it (`agent_changed`, measured); a workflow
  run across the upgrade waiting; evidence made before not counting, and a report made after not
  promoting a draft made before (first review, F2); separation of duties failing open at the
  re-approval (F1); `store verify` reporting every version corrupt (F3); a pin vocabulary the pin
  cannot read (F5); a migration that waited 2.015 s behind a reader of 2 s and ran out at
  5.024 s behind one of 7 s, with reads queued behind it (F7); `AT_THIS_MARK` empty and no way
  back but a restore; four formats widened at `/1` (second review, F10); 453 lines in 61 modules
  to reach. All of it to rename agents none of which holds a NUL byte.
- **The second review's hybrid, now.** It renames exactly the versions this record refuses.
  While there are none it buys a second framing to specify, test and keep; where there are some,
  it keeps serving a set whose former name a hold may name, so holds need recording under both
  names or the version refused anyway. Kept under "Not decided here" for a binary file.
- **Lapse every approval anyway.** An approval of a NUL-free version names that version among all
  that load; lapsing it would make every organization approve again for nothing. Only the
  approvals under a refused name are revoked (point 3).
- **Refuse only where a version comes in.** That is 0.3.2. It leaves a version admitted before, an
  agent from disk and a cached pull loading under a name another set can share; 0.3.3 refuses at
  load.
- **A mark anyway**, to fence 0.3.1 out while 0.3.3 is deployed, so that no older engine admits
  such a version meanwhile. It would make taking 0.3.3 back a database restore; 0.3.2 already
  refuses such a version where it comes in, and `store verify` after the deploy lists anything a
  0.3.1 engine admitted in the window.
- **A new `spec_version`.** Every manifest would be refused until its author changed it, for a rule
  no agent measured breaks.
- **Another encoding for a renamed digest** (lengths in one stream; a canonical JSON list of paths
  and hashes; Go's `h1:`, sorted lines that refuse a newline in a path). Each is a rename, which
  this record does not need; the hybrid shows the one it would take.
