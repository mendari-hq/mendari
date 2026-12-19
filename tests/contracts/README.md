# E6 phase 0 contract evidence

These are observations of the latest published Mendari, 0.5.2, and a comparison of the local
candidate with it. Both write engine `/5` and registry `/4`. This check changes no writer or
service. All examples use synthetic data in disposable SQLite files.

**A new release replaces this baseline.** One release is compared, the latest published
(`tests/support/older.py`). `PREDECESSORS` in `scripts/contract_snapshot.py` holds its tag, commit,
tree and pin, and `BASELINES` in `scripts/check_contracts.py` its evidence and the reviewed
differences from it. Until the release that `tests/support/older.py` pins is the one in both,
nothing compares. The evidence of the release before goes with it: git history keeps it.

## Run from the repository root

Use a checkout with the annotated `v0.5.2` tag, uv and Python 3.12. The
`older-releases` job runs this comparison. To reproduce it locally, use these commands.

```sh
uv sync --frozen
uv run --frozen python scripts/check_contracts.py
uv run --frozen pytest -n0 tests/test_contract_history.py tests/test_contract_observations.py tests/test_contract_counterexamples.py tests/test_api_compatibility.py tests/test_next_layout.py
```

The first full run may need PyPI for the pinned wheel and dependencies. The
application probes use in-process clients and temporary homes. No running
Mendari, external registry, provider, credentials or database is required.
The full check fails on missing predecessor evidence or an unexpected result.
For a faster comparison after installing dependencies, run
`uv run --frozen python scripts/check_contracts.py --candidate-only`. That
mode skips regeneration and the historical trials.

To keep observations for inspection, choose fresh output directories. Neither
producer overwrites an existing directory. The file comparison runs without
the application, site packages or the producer.

```sh
scratch=$(mktemp -d)
uv run --frozen python scripts/contract_snapshot.py predecessor --release 0.5.2 --out "$scratch/0.5.2"
diff -r -x provenance tests/contracts/releases/0.5.2 "$scratch/0.5.2"
uv run --frozen python scripts/contract_snapshot.py candidate --out "$scratch/candidate"
python3 -I -S scripts/check_contracts.py --compare "$scratch/candidate"
```

The last command checks files only. A submitted directory cannot establish
where its files came from. Only the full command collects provenance again.

## What the evidence covers

[The index](releases/0.5.2/index.json) records the annotated tag, commit,
source tree, lock digest, release URL, wheel hash, upload cutoff, both writer
marks, observations and tagged test results. The release that
`tests/support/older.py` pins has to be the one reviewed. Its
identity is fixed independently of the checkout's version. A new stable
pin needs review. The check does not query a live publication index or
verify a signed container image. The next one does.

The generator checks the cached wheel bytes and installed Mendari files
against the published pin and tagged source. It extracts the tag with
`git archive`, validates its release versions and changelog, and installs
the tag's locked development dependencies without the project. The wheel's
own interpreter and dependencies take precedence for the wheel probes.
The tag supplies the tests and fixtures absent from the wheel. A second
interpreter imports the tagged source. Two clean wheel runs and the tagged
source run must agree byte for byte on canonical observations. The candidate
runs in a separate interpreter using the current source.

| Observation | Checks and limits |
| --- | --- |
| [Decisions](releases/0.5.2/decisions.json) | The bundled demo makes automated, pending, shadow and refused decisions with fixed clocks and random draws. Hash mode retains no input text. The driver reads actual stored bytes and initial events, verifies the chain and checks the committed record digest. The checker recomputes that digest independently. These legacy records have no policy replay member. |
| [Events](releases/0.5.2/events.json) | Each store's actual mark, catalog and code inventory must match its own writer pin. The 65 engine and 29 registry kinds are inventories of observed keys and vocabularies. They do not say that each field is required or that this probe emitted every kind. An actual signed publication and withdrawal distinguish private source rows from public statements. |
| [Agent wire](releases/0.5.2/agent.json) | The provider constructs requests, the kit parses and answers them, and the provider validates replies. Fixtures cover omitted and declared actions and outputs, order and ties, service identity, score levels, usage, independent draws, invalid replies, limits and manifest and configuration schema digests. |
| [HTTP](releases/0.5.2/http.json) | The four contract worlds, SMART Backend Services, a named registry with an agent store and a standalone registry expose 266 method and path pairs. Entries bind the full documented operation and reachable local components or explicitly say `hidden`. Paths retain route converters. Static files are outside the inventory. Permissions, roles, security schemes and all 105 retry policies, including writing GETs, are compared. Live examples exercise replay, body mismatch, a sign-in challenge, FHIR metadata, CDS discovery, SMART discovery and registry health. |

The historical examples reproduce rounding at three inclusive thresholds and
two explicit binary64 addition orders. An intentionally invalid adapter passes
integer zero where a named first label was required and loses its automation
cap. This is a warning about a future adapter. It is not a supported manifest.
A separate trial records three starts for the same natural proposal across a
restored pre-proposal copy and a changed input hash key. No effect is run.
Only the predecessor has to reproduce these historical examples. Neither
the release nor the candidate replays another organization's decision.

## Who published the predecessor

`scripts/check_provenance.py` binds the pinned wheel and the engine image to their
publisher: `release.yml` of this repository, run at the release's tag and commit, with a
certificate issued for a GitHub Actions token.

- `releases/0.5.2/provenance/wheel.json` is the provenance PyPI serves for the wheel (PEP 740),
  as it was served. `trusted_root.json` beside it is Sigstore's public root. The script pins the
  digest of each, and verifies the one against the other with no network.
- The full check also asks PyPI for the provenance again, and `cosign` (3.1.6, as the release)
  for the signature and build provenance of the image digest pinned in the script.

```sh
uv run python scripts/check_provenance.py --offline
uv run python scripts/check_provenance.py
```

The full check runs in the `older-releases` job. `tests/test_provenance.py` runs the offline part
and what it must refuse in the default suite. `index.json` still says `image_verification: not
checked`: it records what its own producer saw. This proves who published the files, and says
nothing of what they do.

## The agent protocol between releases

[The request schema](agent-wire/request.schema.json) and
[the response schema](agent-wire/response.schema.json) are written from the
engine's own limits by `scripts/agent_wire_schema.py` (`--check` compares).
Rules that JSON Schema cannot state, such as a sum, a size in bytes or a reply
that has to match its request, are listed by name under `x-mendari-rules`.
`tests/test_agent_wire_schema.py` holds both to the engine, the kit and the
0.5.2 observation above, in the default suite.

`tests/test_agent_compatibility.py` runs the 0.5.2 kit against this tree's
provider and the reverse, over loopback HTTP, each in its own interpreter. The
cases are in `tests/support/agent_wire.py`. It also makes breaking changes to
this tree's side, one at a time, and requires the comparison to fail.

```sh
uv run pytest -m older tests/test_agent_compatibility.py -n0
```

## Comparison and layout boundaries

The released index postdates the tag. Its digest is fixed in
`scripts/check_contracts.py`, separately from the generator, and it binds the
four released files. Never regenerate over a released baseline. The predecessor
observations remain unchanged. A reviewed difference is a file of its own, its digest
pinned in the baseline's `transitions`. Each field in it has an exact path and before and
after values, with an absent side for an addition or removal, under a reason. Duplicate,
wildcard, stale and unclassified differences fail. The candidate and the pinned release
agree on all four surfaces, but for the engine's pin and its /6 records (below) and one
publication. The [0.6.0 publication transition](publication-0.6.0.json) pins one four-event
sequence: the registry's metadata names the engine's version (`engine_release`), so the version
row's digest changes, and the published statement's reference to it. A test makes both digests
again by changing that one field. Two independent registry publications with the same engine
version must produce the same rows and event digests.

The engine /5 pin's metadata also lists five interval fields already understood by 0.5.2.
This tree's pin adds the four fields of a version's findings (`store_versions.validation`), which
0.5.2 already writes and reads too: a reviewed difference, `version-findings-pin.json`. The
other, `engine-6-record.json`, is mendari-engine/6: each case's record is
`mendari.decision-record/2`, with its replay member (`policy_replay`) and its format, and its
`decision.created` chains that record's digest; the engine's mark, catalog and pin are /6's,
and its value sets gain the four the record's format and its member's take.
The observation requires their exact declaration and the pin's digest. The physical
catalog, event payloads and value sets must match the predecessor. A changed constraint or
unknown keyword also changes its operation digest. Phase 0 makes no inference that an
undemonstrated change is compatible. The HTTP gate below makes that inference for schemas
and removes nothing from this one. The checker reads regular files only, each at most
1 MiB (4 MiB for OpenAPI documents), rejects duplicate names and nonfinite numbers, and
bounds nesting and node count. It reports a location without dumping payloads.

The [API guide](../../docs/guides/api.md#operations-without-keyed-replay)
lists every operation outside keyed replay.

## HTTP compatibility

After equality, a second gate reads the OpenAPI operations themselves.
[openapi-0.5.2.json](openapi-0.5.2.json) holds every operation 0.5.2 documented,
with the definitions it reaches. Each is stored under its digest in the pinned
`http.json`, so the file cannot say anything the release did not. The full check
collects it again from the wheel.
`tests/support/http_inclusion.py` then asks, for each operation of 0.5.2 in each
application configuration:

- does the new request schema accept everything the old one did (old ⊆ new)?
- does the old response schema accept everything the new one allows (new ⊆ old,
  for each status)?
- does the new request still declare every field and parameter the old one did, with the
  same default? An open object accepts any name, so without this a removed field would pass and
  a client's value would be ignored;
- are security, scopes, permissions, roles, the retry policy, required headers and
  the set of statuses the same?

`tests/support/schema_inclusion.py` decides A ⊆ B for a declared subset of JSON
Schema 2020-12, and never guesses. A keyword outside the subset, two different
patterns or a comparison past its work limit is `unknown`, with a JSON pointer, and
fails like a break does. `tests/test_api_compatibility.py` holds the
counterexamples and checks the answer against jsonschema on generated schemas.

Some limits are deliberate. An optional request property is compatible only where
the old schema refused unknown properties, since it could otherwise already arrive
with any value. A parameter 0.5.2 never declared counts as never sent. Added response
headers are compatible. Hidden routes publish no schema, so each is `unknown`. The
gate compares what is documented and does not prove that a server keeps to it.

[http-compatibility-0.5.2.json](http-compatibility-0.5.2.json) lists what the gate cannot
show, reviewed, with a reason for each group. Its only entries now are the 26 operations with
no published schema. An entry names its exact pointer, operation and configurations, and the
digest of both sides. Wildcards, duplicates and stale entries fail, and the file's own digest
is pinned in `scripts/check_contracts.py`. Reviewing an entry means finding out what 0.5.2
did. Any other change that breaks a 0.5.2 client does not belong there. To see every
difference with its digest, call `http_inclusion.differences`.

To collect the released operations again, write them to a new file:

```sh
uv run --frozen python scripts/contract_snapshot.py predecessor --release 0.5.2 --out "$scratch/again" --documents "$scratch/openapi.json"
cmp tests/contracts/openapi-0.5.2.json "$scratch/openapi.json"
```

**The tag ships its own whole-suite hook.** The released index records
`layout_hook: true`. The [previous-suite collector](../../notes/plans/e6-previous-suite.md)
checks the tracked bytes of the release, including that hook, before using
a template. The contract snapshot has a separate SQLite control.
Its adapter in `tests/support/next_layout.py` runs two named tests from the
tagged source.
After the original `db_target` fixture supplies a private path, the adapter
copies an empty, unchanged store created by the predecessor into it. It
checks the catalog, trigger and mark before and after the test and verifies
the resulting hash chain independently. The engine test writes two events
and the registry test writes eight. In a separate run, an additional required
column without a default must have that same engine test refused at the open, by the exact
layout error, with zero committed events. A skip, no result, another
failure or a passing negative control fails the check.

The two-test snapshot checks only that control. The
[full released suite](../../notes/plans/e6-previous-suite.md#version-052)
uses the tag's own hook. The independent check rebuilds all four summaries
from collection, phase and worker reports. It checks file, memory and
Postgres witnesses and lists child launches without direct reports.
The [signed-image return](../../notes/plans/e6-previous-suite.md#signed-image-and-two-store-return)
rehearses two-store restore at the same marks. A change of writer generation,
policy replay and off-machine recovery each need separate evidence.

## The stored record and the chained events

[`stored/`](stored) holds a JSON Schema for each kind of chained event, by store and revision,
and one for a decision's stored record. Each names the writer marks it is of. They are test
evidence, and no page of the documentation site publishes them: ADR-0040 is still a proposal.
`uv run python scripts/event_schemas.py --check` holds their inventory equal to the writer pins
and to the code's kinds. `tests/test_stored_contracts.py` runs the same check on every run, with
the vectors in `stored/vectors`. At the end of a run, `tests/support/stored_contracts.py` checks
every event and record the product wrote against its schema, and a row that breaks one fails the
run.

[`stored/rules.json`](stored/rules.json) lists what no pin holds: the equalities between an event
and its payload, and each place a schema closes with the values it allows there. The inventory
check holds the schemas to it, and nothing writes it: a rule that changes is changed in both by
hand.

A record of mark 6 was written by Mendari's code in a test, on synthetic data, and kept whole:
one, written by the code for a prefetch key with no template (`decide_fhir`'s `sources`), has
an entry with no `resource`. An event of mark 6 is its mark-5 vector with `writer` 6: mark 6
changed no event, and the chain's hash leaves `writer` out. Of mark 5, one record's prefetch
entry has lost its `resource` by hand, as the code writes for a key with no template.
For an earlier mark, `agent.published` and `agent.yanked` hold what the released 0.5.0 chained, in the
envelope of a current row. The earlier `decision.created`, `report.shared` and
`site.ticket_issued` are current events put into the shape of the tagged source: none was read
from a released database. Their hashes are therefore not their rows' own.
The evaluations' ids and one publisher key's subject were replaced with plain ones, which the
secret scan does not take for keys.
