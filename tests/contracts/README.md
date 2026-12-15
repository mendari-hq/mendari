# E6 phase 0 contract evidence

This is an observation of published Mendari 0.5.0 and a comparison with the
local candidate. The release writes engine `/5` and registry `/3`. The candidate
writes engine `/5` and registry `/4`. This check changes no writer or service.
All examples use synthetic data in disposable SQLite files.

## Run from the repository root

Use a checkout with the annotated `v0.5.0` tag, uv and Python 3.12. The
`older-releases` job runs this comparison. To reproduce it locally, use these commands.

```sh
uv sync --frozen
uv run --frozen python scripts/check_contracts.py
uv run --frozen pytest -n0 tests/test_contract_history.py tests/test_contract_observations.py tests/test_contract_counterexamples.py tests/test_next_layout.py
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
uv run --frozen python scripts/contract_snapshot.py predecessor --out "$scratch/release"
diff -r tests/contracts/releases/0.5.0 "$scratch/release"
uv run --frozen python scripts/contract_snapshot.py candidate --out "$scratch/candidate"
python3 -I -S scripts/check_contracts.py --compare "$scratch/candidate"
```

The last command checks files only. A submitted directory cannot establish
where its files came from. Only the full command collects provenance again.

## What the evidence covers

[The index](releases/0.5.0/index.json) records the annotated tag, commit,
source tree, lock digest, release URL, wheel hash, upload cutoff, both writer
marks, observations and tagged test results. The newest stable entry in
`tests/support/older.py` selects the predecessor by numeric version. Its
identity is fixed independently of the checkout's version. A new stable
pin needs review. The check does not query a live publication index or
verify a signed container image.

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
| [Decisions](releases/0.5.0/decisions.json) | The bundled demo makes automated, pending, shadow and refused decisions with fixed clocks and random draws. Hash mode retains no input text. The driver reads actual stored bytes and initial events, verifies the chain and checks the committed record digest. The checker recomputes that digest independently. These legacy records have no policy replay member. |
| [Events](releases/0.5.0/events.json) | Each store's actual mark, catalog and code inventory must match its own writer pin. The 65 engine and 27 released registry kinds are inventories of observed keys and vocabularies. They do not say that each field is required or that this probe emitted every kind. An actual signed publication and withdrawal distinguish private source rows from the candidate's public statements. |
| [Agent wire](releases/0.5.0/agent.json) | The provider constructs requests, the kit parses and answers them, and the provider validates replies. Fixtures cover omitted and declared actions and outputs, order and ties, service identity, score levels, usage, independent draws, invalid replies, limits and manifest and configuration schema digests. |
| [HTTP](releases/0.5.0/http.json) | The four contract worlds, SMART Backend Services, a named registry with an agent store and a standalone registry expose 247 method and path pairs. The candidate exposes 265. Entries bind the full documented operation and reachable local components or explicitly say `hidden`. Paths retain route converters. Static files are outside the inventory. Permissions, roles, security schemes and all 105 retry policies, including writing GETs, are compared. Live examples exercise replay, body mismatch, a sign-in challenge, FHIR metadata, CDS discovery, SMART discovery and registry health. |

The historical examples reproduce rounding at three inclusive thresholds and
two explicit binary64 addition orders. An intentionally invalid adapter passes
integer zero where a named first label was required and loses its automation
cap. This is a warning about a future adapter. It is not a supported manifest.
A separate trial records three starts for the same natural proposal across a
restored pre-proposal copy and a changed input hash key. No effect is run.
Only the predecessor has to reproduce these historical examples. The candidate
must refuse the cross-organization replay that the release allowed.

## Comparison and layout boundaries

The released index postdates the tag. Its digest is fixed in
`scripts/check_contracts.py`, separately from the generator, and it binds the
four released files. Never regenerate over an older baseline. The checker pins
the [registry differences](registry-4.json),
[paired readiness descriptions](paired-readiness.json) and
[guarded writes and archive access](guarded-writes.json) separately. The
six readiness entries cover the same handler across the six application
configurations. They describe the registry's check and the shared time
limit. The predecessor observations remain unchanged. Each field has an
exact path and before and after values, with an absent side for an addition
or removal. The groups explain the replay fix, registry migration, new log
routes, revised withdrawal descriptions, administrative archive lookup and
the original per-route retry operation and response. The four new dispatch
attributes are included for every observed route, even when inactive.
Eight explanation-only changes describe repeat behavior for scheduled
work, checks, publisher keys and immutable publications. Each entry pins
the exact old and new `reason`. The policy stays the same. The
[API guide](../../docs/guides/api.md#operations-without-keyed-replay)
lists every operation outside keyed replay.
The engine /5 pin's metadata also lists five interval fields already
understood by 0.5.0. The observation requires their exact declaration and
the revised pin digest. The physical catalog, event payloads and value sets
must still match the predecessor. Duplicate, wildcard, stale and
unclassified differences fail. A changed constraint or unknown keyword also
changes its operation digest. Phase 0 makes no inference that an undemonstrated
change is compatible. The checker reads regular files only, each at most 1 MiB,
rejects duplicate names and nonfinite numbers, and bounds nesting and node count.
It reports a location without dumping payloads.

**The tag has no layout hook.** The external test adapter in
`tests/support/next_layout.py` runs two named tests from the tagged source.
After the original `db_target` fixture supplies a private path, the adapter
copies an empty, unchanged store created by the predecessor into it. It
checks the catalog, trigger and mark before and after the test and verifies
the resulting hash chain independently. The engine test writes two events
and the registry test writes seven. In a separate run, an additional required
column without a default must cause that same engine test to fail on the
specific SQLite insert with zero committed events. A skip, no result, another
failure or a passing negative control fails the check.

This evidence does not establish expanded-layout compatibility. The full
predecessor suite, Postgres and in-memory coverage, migration and rollback
proofs, protocol inclusion and mixed-version client
tests, independent release signatures, policy replay and recovery drills remain
separate work. Existing writer-pin, older-release and E5 checks still apply.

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

A vector of the current mark was written by Mendari's code in a test, on synthetic data. One
record's prefetch entry has lost its `resource`, as the code writes for a key with no template.
For an earlier mark, `agent.published` and `agent.yanked` hold what the released 0.5.0 chained, in the
envelope of a current row. The earlier `decision.created`, `report.shared` and
`site.ticket_issued` are current events put into the shape of the tagged source: none was read
from a released database. Their hashes are therefore not their rows' own.
The evaluations' ids and one publisher key's subject were replaced with plain ones, which the
secret scan does not take for keys.
