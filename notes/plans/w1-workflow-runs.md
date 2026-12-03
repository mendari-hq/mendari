# W1: Workflow runs Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A decide call can name the decisions it follows (`after=<decision id>`). Mendari links
them into a workflow run, records the run in the audit chain, caps automation while anything
earlier in the run is unsettled, and shows the run through the API, FHIR and the console.

**Architecture:** The rules are pure functions in a new module, `core/runs.py`, and the cap is
step 9 of `apply_policy`, built on step 7's `lowered`. The store reads a run in one read session
(`core/audit/_runs.py`) and keeps it in two new columns of `decisions`, behind the engine's mark
`mendari-engine/3` (ADR-0028). Nothing changes for a decision that names no `after`: its record,
its hash, its round trips and its agent's service request stay as they are, and only its FHIR
Task gains a `groupIdentifier`.

**Tech Stack:** Python 3.11 to 3.13, uv, pydantic v2, FastAPI, SQLite and Postgres, ES-module
dashboard (no build step), pytest with Playwright for the browser suite, mutmut.

**Spec:** `notes/workflows.md` (approved by the owner 2026-12-03): §1, §2, the W1 part of §5, §6,
and "Waves, and their order". Read it whole first.

## Global Constraints

- **When it starts.** Start once 0.2.2 (#395) and the test measures (#397) are both merged into
  main, on the branch `eng/w1-workflow-runs` from main. Line numbers below were read on 0.2.2's
  branch (`19004f27`), so re-read each named function on main before changing it.
- **Design review first.** An independent reviewer checks this plan before Task 1, as every
  wave's plan is checked, and each of its findings is settled first.
- **Spec version.** Stays `"0.4"`. W1 changes no manifest.
- **Policy only lowers automation.** The run cap turns AUTO into HUMAN_REVIEW and nothing else.
  Nothing lifts it, governance included, and no manifest switches it off.
- **Unlinked decisions don't change.** A decision without `after` keeps:
  - its record's keys and its hash;
  - its service request;
  - its round-trip figures;
  - its FHIR rendering, except the new `groupIdentifier` the changelog names.
- **Limits:** `MAX_AFTER = 16` ids a call may name, `MAX_RUN = 200` decisions a run may hold,
  `MAX_ID_CHARS = 100` characters an id may have (as `ActionRequest.decision_id`).
- **Words.** It is a "workflow run" (a "run"), never a "case": "case" already means one input to
  decide. Short ids in reasons and the console are the first 8 characters of a decision id.
- **No PHI, ever.** Run views, reasons and reports carry ids and states only.
- **ADR-0028.** The table change raises the engine's mark to `mendari-engine/3`, with its
  migration, its pin (`tests/pins/mendari-engine-3.json`) and the older-releases tests. The
  registry's mark stays `/2`.
- **The E0 measures hold.** Branch coverage floors only rise. The gate code (`core/policy.py`,
  `core/spec.py` and now `core/runs.py`) keeps a mutation score of 100%, with any equivalent
  mutant recorded with its reason. Both are checked by `scripts/check_coverage.py` and
  `scripts/check_mutants.py`.
- **Commits.** Use `git commit -s`, small and pushed as you go. Never rebase or force-push.
- **Who does what at the end.** Two independent reviews follow the last task, and every finding
  is fixed and re-checked until clean. CI must be green on every check. Merging W1 deploys it
  and migrates the hosted database to `/3` (`MENDARI_MIGRATE=on`), so the merge waits for the
  owner's go. So does the release.

## Review Focus

These five conditions are most likely to bite a caller, and no task would exercise them
unprompted. Each has its test in the task that owns the code.

1. **A decision of another organization named in `after`.** It must be refused exactly as an
   unknown id is: a `404`, the same body, nothing recorded. Otherwise the answer tells one
   organization which ids exist in another. (Task 5)
2. **A busy store while the run is read.** The call is refused (`503`) before any provider runs,
   so nothing is spent or recorded. (Task 4)
3. **A review that lands while the next step is deciding.** The decision keeps what it read
   (the cap errs toward a person), and its record says the earlier step was waiting. (Task 4)
4. **A shadow run where something besides shadow mode also held a step.** For example, an
   operator's hold. That step was not settled, so the next one still waits. (Task 4)
5. **A deploy between two steps** (another agent digest). The later step goes to a person,
   naming the earlier one. (Task 4)

---

### Task 1: The run's rules (`core/runs.py`)

**Files:**
- Create: `src/mendari/core/runs.py`, `tests/test_runs.py`
- Modify: `src/mendari/errors.py` (two classes), `src/mendari/server/errors.py` (`_STATUS`),
  `pyproject.toml` (`[tool.mutmut]`)

**Interfaces:**
- Consumes: `Outcome` (`mendari.core.spec`), `MendariError` and `AgentNotFoundError`
  (`mendari.errors`).
- Produces:
  - Constants: `MAX_AFTER = 16`, `MAX_RUN = 200`, `MAX_ID_CHARS = 100`,
    `SETTLED = "settled"`, `WAITS = "waits"`, `BLOCKED = "blocked"`, `SAME = "same"`,
    `OTHER = "other"`.
  - Reason texts, each `.format(id=...)` with a short id:
    - `RUN_WAITS = "an earlier decision in its run ({id}) waits for a person"`
    - `RUN_BLOCKED = "an earlier decision in its run ({id}) was blocked"`
    - `RUN_OTHER_VERSION = "an earlier decision in its run ({id}) was made by another version of the agent"`
  - `@dataclass(frozen=True) class RunRow`: `id: str`, `created_at: str`, `outcome: Outcome`,
    `review_status: str`, `digest: str`, `after: tuple[str, ...]`,
    `shadow: Outcome | None`. This is what the store reads of one decision. `shadow` is the live
    outcome a shadow decision was held from, and is None for a live decision.
  - `@dataclass(frozen=True) class Upstream`: `id: str`, `state: str`, `version: str`, and
    `to_dict() -> dict[str, str]`.
  - `@dataclass(frozen=True) class RunLink`: `id: str` (the run's id, its first decision's),
    `after: tuple[str, ...]`, `upstream: tuple[Upstream, ...]`; `to_dict() -> dict[str, Any]`
    gives `{"id", "after", "upstream": [...]}`; `@classmethod from_dict(data) -> RunLink`.
  - `named(after: Sequence[str]) -> tuple[str, ...]`
  - `state_of(row: RunRow, *, shadow: bool) -> str`
  - `link(after: tuple[str, ...], run: str, rows: Sequence[RunRow], *, digest: str, shadow: bool) -> RunLink`
  - `run_caps(found: RunLink) -> tuple[str, ...]`
  - `class RunConflict(MendariError)`, answered `409`, and `class RunLimit(MendariError)`,
    answered `422`.

- [ ] **Step 1: Write the failing tests** in `tests/test_runs.py`.

```python
def test_named_strips_drops_empty_ids_and_keeps_the_first_of_each_in_order():
    assert runs.named([" a ", "", "b", "a"]) == ("a", "b")

def test_named_refuses_too_many_ids_and_too_long_an_id():
    with pytest.raises(RunLimit, match="more than 16"):
        runs.named([f"d{i}" for i in range(17)])
    with pytest.raises(RunLimit, match="at most 100 characters"):
        runs.named(["x" * 101])

@pytest.mark.parametrize(("outcome", "review", "held_from", "in_shadow", "state"), [
    (AUTO, "not_required", None, False, "settled"),
    (HUMAN_REVIEW, "pending", None, False, "waits"),
    (ABSTAIN, "pending", None, False, "waits"),
    (HUMAN_REVIEW, "resolved", None, False, "settled"),
    (ABSTAIN, "resolved", None, False, "settled"),
    (BLOCK, "not_required", None, False, "blocked"),
    (HUMAN_REVIEW, "pending", AUTO, True, "settled"),         # shadow mode alone held it
    (HUMAN_REVIEW, "pending", HUMAN_REVIEW, True, "waits"),   # live, it went to a person too
])
def test_the_state_the_run_cap_reads(outcome, review, held_from, in_shadow, state): ...

def test_link_takes_every_decision_it_follows_and_no_other_branch_oldest_first():
    # rows: R; A after R; B after R; C after A. link(("C",), ...) has upstream ids R, A, C.
    ...

def test_link_marks_a_decision_of_another_digest_as_another_version(): ...

def test_link_refuses_a_live_decision_after_a_shadow_one_and_the_reverse():
    # RunConflict, "a live decision cannot follow a shadow decision, nor a shadow decision a live one"
    ...

def test_link_refuses_a_run_that_already_holds_200_decisions():
    # RunLimit, f"run {run[:8]} holds 200 decisions, the most one run holds"
    ...

def test_run_caps_say_each_unsettled_upstream_decision_in_order():
    found = RunLink("r" * 36, ("b" * 36,), (
        Upstream("r" * 36, "settled", "same"),
        Upstream("a" * 36, "waits", "same"),
        Upstream("b" * 36, "blocked", "other"),
    ))
    assert runs.run_caps(found) == (
        "an earlier decision in its run (aaaaaaaa) waits for a person",
        "an earlier decision in its run (bbbbbbbb) was blocked",
        "an earlier decision in its run (bbbbbbbb) was made by another version of the agent",
    )

def test_run_caps_are_none_when_every_upstream_decision_is_settled_and_the_same_version(): ...

def test_a_run_link_reads_back_from_its_dict(): ...
```

- [ ] **Step 2: Run them to see them fail.** Run `uv run pytest tests/test_runs.py -q`. Expected:
  FAIL on importing `mendari.core.runs`.

- [ ] **Step 3: Implement `src/mendari/core/runs.py`.**
  - `named` strips each id, drops empty ones and keeps the first of each in order. It raises
    `RunLimit(f"after names {n} decisions, more than {MAX_AFTER}")` past 16, and
    `RunLimit(f"a decision id is at most {MAX_ID_CHARS} characters")`.
  - `state_of` decides as follows:
    - AUTO is settled.
    - HUMAN_REVIEW or ABSTAIN with `review_status == "resolved"` is settled.
    - BLOCK is blocked.
    - In a shadow run (`shadow=True`), a pending decision whose `row.shadow is Outcome.AUTO`
      is settled.
    - Everything else waits.
  - `link` walks back from the ids in `after`, through each row's own `after` within `rows`, and
    keeps every decision it reaches, sorted by `(created_at, id)`. `version` is `SAME` when
    `row.digest == digest`, else `OTHER`.
    - An id in `after` missing from `rows` raises `AgentNotFoundError(f"unknown decision {id}")`.
    - A named row whose shadow-ness differs from the call's raises
      `RunConflict("a live decision cannot follow a shadow decision, nor a shadow decision a live one")`.
    - `len(rows) >= MAX_RUN` raises
      `RunLimit(f"run {run[:8]} holds {MAX_RUN} decisions, the most one run holds")`.
  - `run_caps` gives, for each upstream decision in order, `RUN_WAITS` or `RUN_BLOCKED` by its
    state, then `RUN_OTHER_VERSION` where its version is `OTHER`.
  - In `errors.py`, add both classes with one-line docstrings. In `server/errors.py`, add
    `RunConflict: 409` and `RunLimit: 422` to `_STATUS`.
  - In `[tool.mutmut]`, add `"src/mendari/core/runs.py"` to `only_mutate` and
    `"tests/test_runs.py"` to `pytest_add_cli_args_test_selection`.

- [ ] **Step 4: Run them to see them pass,** then the mutation score.
  - `uv run pytest tests/test_runs.py -q` passes.
  - `rm -rf mutants && PYTHONHASHSEED=0 uv run mutmut run`, then
    `uv run python scripts/check_mutants.py --budget 600 --base origin/main`, exits 0 at
    100.00%.

- [ ] **Step 5: Commit.** Run `git add src/mendari/core/runs.py src/mendari/errors.py src/mendari/server/errors.py pyproject.toml tests/test_runs.py`, then `git commit -s -m "A workflow run's rules: what an earlier decision's state is, and what the run cap says"`.

### Task 2: Step 9, the run cap (`core/policy.py`)

**Files:**
- Modify: `src/mendari/core/policy.py` (`apply_policy`, `PolicyInputs`, the module docstring)
- Test: `tests/test_policy.py`, `tests/test_caps_together.py`

**Interfaces:**
- Consumes: `lowered` (step 7's helper, unchanged), and `run_caps` from Task 1, whose output is
  what `run` carries.
- Produces: `apply_policy(..., actions: Sequence[str] = (), run: Sequence[str] = ()) -> PolicyResult`
  and `PolicyInputs.run: Sequence[str] = ()`, which `PolicyInputs.apply` passes on.

- [ ] **Step 1: Write the failing tests.**

```python
WAITS = "an earlier decision in its run (aaaaaaaa) waits for a person"

def test_the_run_cap_turns_auto_into_human_review_saying_a_person_decides():
    result = apply_policy(manifest, confident, {}, run=(WAITS,))
    assert result.outcome is Outcome.HUMAN_REVIEW
    assert result.reasons[-1] == f"{WAITS}; a person decides"

def test_the_run_cap_keeps_an_outcome_already_going_to_a_person_and_adds_its_reason(): ...
def test_the_run_cap_leaves_a_block_standing_with_its_reason_as_a_note():
    assert result.outcome is Outcome.BLOCK and result.reasons[-1] == WAITS
def test_the_run_cap_comes_after_the_actions_cap(): ...   # reasons end "x; a person decides", f"{WAITS}; a person decides"
def test_no_governance_approval_lifts_the_run_cap(): ...  # a level-2 agent approved to automate still goes to a person
def test_policy_inputs_carry_the_run_cap_to_a_replay(): ...
```

In `tests/test_caps_together.py`, extend the test of every cap together so the run cap's reason
comes last.

- [ ] **Step 2: Run them to see them fail.** Run
  `uv run pytest tests/test_policy.py tests/test_caps_together.py -q`. Expected: FAIL with
  `unexpected keyword argument 'run'`.

- [ ] **Step 3: Implement.**
  - `apply_policy` returns `lowered(_action_capped(lowered(decided, caps), actions), run)`.
  - `PolicyInputs` gains `run`, and `apply` passes it.
  - In the module docstring, step 8 loses the word "last", "Steps 3 to 8" becomes "Steps 3 to 9",
    and "`apply_policy` is all eight" becomes "all nine".
  - Add step 9, word for word:

    > 9. The `run` cap (ADR-0030), last: what came before the decision in its workflow run. A
    > decision is never more automated than the run before it. An earlier decision that waits
    > for a person, was blocked, or was made by another version of the agent turns AUTO into
    > HUMAN_REVIEW, each a reason. A decision already going to a person keeps its outcome and
    > gets the same reasons, and a BLOCK stands with each as a note, as step 7's caps do.
    > Nothing lifts it.

- [ ] **Step 4: Run them to see them pass,** then the mutation score as in Task 1, Step 4.

- [ ] **Step 5: Commit.** `git commit -s -m "Step 9: a decision is never more automated than the run before it"`.

### Task 3: Mark 3, with the run in the record and the database

**Files:**
- Create: `src/mendari/core/audit/_runs.py`, `tests/test_run_store.py`, and
  `tests/pins/mendari-engine-3.json` (written by the run in Step 6).
- Modify:
  - `src/mendari/core/decision.py`: the `DecisionResult` fields, `to_dict`.
  - `src/mendari/core/audit/_schema.py`: `ENGINE_SCHEMA`, `_TABLES`, `_migrate`.
  - `src/mendari/core/audit/_decisions.py`: the INSERT.
  - `src/mendari/core/audit/_verify.py`, beside the `_DECISION_CHAINED` check.
  - `src/mendari/core/audit/__init__.py`: `AuditStore`'s bases gain `_Runs`.
  - `pyproject.toml`: in the import-linter layers, add `_runs` to the top layer.
  - Tests: `tests/support/released.py`, `tests/support/writer_pin.py`, and every test naming the
    mark: `tests/test_migrate.py`, `tests/test_schema_baseline.py`, `tests/test_writer_fence.py`
    (its stand-in for "a newer release" becomes `/4`), `tests/test_deploy.py`,
    `tests/test_site_e2e.py`.
  - Docs: `docs/operations/upgrades.md`, `docs/operations/incident-runbook.md`.

**Interfaces:**
- Consumes: `RunLink`, `RunRow`, `link`, `RunConflict` and `MAX_RUN` (Task 1).
- Produces:
  - `DecisionResult.run: RunLink | None = None` and `DecisionResult.shadow: Outcome | None = None`.
    `to_dict` (and so `to_record`) gains `"run": run.to_dict()` and
    `"shadow": {"outcome": shadow.value}`, each only when set.
  - `AuditStore.run_rows(after: tuple[str, ...], *, agent_id: str) -> tuple[str, list[RunRow]]`
    returns the run's id and every decision of it.
  - `AuditStore.run(run_id: str) -> dict[str, Any] | None` returns
    `{"id", "agent_id", "shadow": bool, "decisions": [...]}`. Each decision has exactly `id`,
    `created_at`, `agent_version`, `outcome`, `recommendation`, `priority`, `review_status`,
    `final_label`, `human_override`, `reviewer`, `resolved_at` and `after`, in the order made.
    It returns None when no decision of the run is in this organization.
  - New columns `decisions.run_id` (NULL for a decision that started its own run) and
    `decisions.after_ids` (a JSON list, NULL without `after`), and the index `decisions_run`.

- [ ] **Step 1: Write the failing tests.** Those in `tests/test_run_store.py` run on SQLite and
  Postgres (`db_target`).

```python
def test_a_decision_without_a_run_records_as_before():
    # record keys == the key set a 0.2.2 decision of the same result recorded (listed in the test);
    # the row's run_id and after_ids are NULL
def test_a_linked_decision_keeps_its_run_in_its_record_and_its_columns(): ...
def test_a_shadow_decision_records_the_outcome_it_was_held_from(): ...
def test_run_rows_reads_the_named_decisions_and_their_whole_run_in_one_read_session(): ...  # one snapshot, two statements at most
def test_run_rows_answers_unknown_another_organizations_and_another_agents_alike():
    # AgentNotFoundError("unknown decision <id>") for each of the three, with the same text
def test_run_rows_refuses_ids_of_two_runs(): ...   # RunConflict("after names decisions of two runs; a decision joins one run")
def test_a_run_reads_in_the_order_made_with_ids_and_states_only(): ...   # no "record", no input
def test_another_organizations_run_reads_as_none(): ...
def test_verify_breaks_where_a_run_column_differs_from_its_record(): ...
def test_verify_breaks_where_after_names_no_earlier_decision_of_the_organization(): ...
```

In `tests/test_migrate.py`:

```python
def test_a_store_at_mark_2_migrates_to_3_and_matches_a_new_store(): ...   # catalog equal, SQLite and Postgres
def test_migrate_check_says_2_would_be_migrated_to_3():
    # "mendari-engine: /2, would be migrated to /3"
```

- [ ] **Step 2: Run them to see them fail.** Run
  `uv run pytest tests/test_run_store.py tests/test_migrate.py -q`.

- [ ] **Step 3: Implement the schema and the migration.**
  - `ENGINE_SCHEMA` gets `version=3`.
  - In `_TABLES`, `decisions` gains `run_id TEXT` and `after_ids TEXT` as its last columns
    ("last, where a migration adds it"), and the statements gain
    `CREATE INDEX IF NOT EXISTS decisions_run ON decisions (run_id, created_at);`.
  - `_migrate` gets a new step, documented as "2 to 3: a decision's workflow run (ADR-0030)":

    ```python
    if found < 3:
        db.all("ALTER TABLE decisions ADD COLUMN run_id TEXT")
        db.all("ALTER TABLE decisions ADD COLUMN after_ids TEXT")
    ```

    The index comes from the schema's DDL, as `monitor_days` did in 1 to 2.
  - `_Decisions.record` writes `run_id = result.run.id` and
    `after_ids = json.dumps(list(result.run.after))` when `result.run`, else NULL for both.

- [ ] **Step 4: Implement the reads and `verify`.**
  - `_Runs.run_rows` runs one `snapshot` with at most two statements, both under the
    organization's `_scope()`:
    1. It reads the named rows: `id`, `run_id`, `agent_id`. An id it doesn't find, or one of
       another agent, raises `AgentNotFoundError(f"unknown decision {id}")`. The text is the
       same as the 404 of `/api/audit/{id}`. Ids in more than one run (`run_id or id`) raise the
       `RunConflict` above.
    2. It reads every decision `WHERE (id = ? OR run_id = ?)`, ordered by `created_at, id`, with
       `LIMIT MAX_RUN + 1`. Each becomes a `RunRow`: `digest` from `record["agent"]["digest"]`,
       `shadow` from `record.get("shadow", {}).get("outcome")`, and `after` from `after_ids`.
       The record is read for those two keys only, and nothing of it is returned.
  - `_Runs.run` selects the decisions' columns only, never `record`, except the first decision's
    `record` for `shadow`.
  - `verify` checks:
    - the row's `run_id` and `after_ids` equal its record's `run.id` and `run.after`, or are NULL
      with no `run`;
    - each `after` id is a decision of the same organization and agent, made before it.

- [ ] **Step 5: Update the tests that name the mark.**
  - In `released.py`, `RELEASED_SCHEMAS` gains `mendari-engine/2`, read from
    `tests/pins/mendari-engine-2.json`'s `schema`. `downgrade` learns 3 to 2: drop
    `decisions_run`, `run_id` and `after_ids`, then fence and mark at 2.
  - In `writer_pin.py`, declare the new vocabularies beside the record's others:
    - `run.upstream[].state`: `settled`, `waits`, `blocked`;
    - `run.upstream[].version`: `same`, `other`;
    - `shadow.outcome`: the four outcomes.
  - Then the files listed above, and the two operations pages, where they say `/2` of the
    current mark.

- [ ] **Step 6: Run everything and write the pin.**
  - `uv run pytest tests/test_run_store.py tests/test_migrate.py tests/test_writer_fence.py tests/test_schema_baseline.py -q`,
    on SQLite and with `MENDARI_TEST_DATABASE_URL` (Postgres).
  - `MENDARI_WRITE_PIN=1 uv run pytest -n 6` (a whole run that passes) writes
    `tests/pins/mendari-engine-3.json`.
  - Then `uv run pytest -n 6` passes on SQLite and Postgres, `uv run lint-imports` keeps every
    contract, and `uv run mypy src tests` is clean.

- [ ] **Step 7: Commit.** `git commit -s -m "Mark 3: a decision's workflow run, in its record and two columns"`.

### Task 4: The engine links a decision (`Decision.decide`)

**Files:**
- Modify: `src/mendari/core/decision.py` (`decide`, `decide_fhir`)
- Test: `tests/test_run_decisions.py` (new; decides with the fixture agent
  `mendari-test/triage` on a store)

**Interfaces:**
- Consumes: `named`, `link` and `run_caps` (Task 1), `PolicyInputs.run` (Task 2),
  `AuditStore.run_rows` and `DecisionResult.run`/`shadow` (Task 3).
- Produces: `Decision.decide(inputs, *, ..., shadow: bool = False, after: Sequence[str] = ()) -> DecisionResult`
  and `Decision.decide_fhir(..., shadow: bool = False, after: Sequence[str] = ())`, which passes
  `after` to `decide`.

- [ ] **Step 1: Write the failing tests.**

```python
def test_a_decision_after_an_automated_one_can_automate(): ...
def test_a_decision_after_one_that_waits_goes_to_a_person_naming_it():
    assert later.outcome is Outcome.HUMAN_REVIEW
    assert later.reasons[-1] == f"an earlier decision in its run ({first.id[:8]}) waits for a person; a person decides"
def test_once_the_earlier_decision_is_reviewed_the_next_can_automate(): ...
def test_a_decision_after_a_block_goes_to_a_person(): ...
def test_a_decision_after_another_digest_goes_to_a_person_naming_it(): ...           # Review Focus 5
def test_a_decision_joins_the_run_of_its_first_decision_through_any_member():
    # A; B after A; C after B: C.run.id == A.id, and C.run.upstream ids == (A.id, B.id)
def test_links_are_checked_before_the_input_and_before_any_provider_runs(): ...    # unknown id: 404 error, provider never called, nothing recorded
def test_a_busy_store_on_the_run_read_refuses_before_any_provider_runs(): ...      # Review Focus 2: StoreBusy raised, provider calls 0, no record
def test_a_review_landing_after_the_read_does_not_change_the_decision(): ...       # Review Focus 3: record says "waits"
def test_a_refused_input_after_a_decision_is_recorded_in_its_run(): ...
def test_a_shadow_run_counts_a_step_shadow_mode_alone_held_as_settled(): ...
def test_a_shadow_step_another_hold_also_held_still_waits(): ...                   # Review Focus 4
def test_a_decision_without_after_is_decided_and_recorded_as_before(): ...
```

- [ ] **Step 2: Run them to see them fail.** Run `uv run pytest tests/test_run_decisions.py -q`.
  Expected: FAIL with `unexpected keyword argument 'after'`.

- [ ] **Step 3: Implement, in this order inside `decide`.**
  1. `named(after)` comes first, before anything touches the store.
  2. With any ids:
     - Raise `ValueError` when `self.store is None`.
     - After `check_writable()` and `ready_to_keep()`, and before the input is checked or the
       budget admits the decision, call
       `run_id, rows = self.store.run_rows(ids, agent_id=self.agent.id)` and then
       `found = link(ids, run_id, rows, digest=self.agent.digest, shadow=shadow)`.
     - `StoreBusy` propagates (the route answers `503`).
  3. Pass `run=run_caps(found)` to `PolicyInputs` (or `()` without a link).
  4. For a shadow decision, also apply the policy to the same `PolicyInputs` with the `hold`
     string as it would be without its shadow note. That gives `DecisionResult.shadow`, the live
     outcome. The `hold` string a shadow decision is decided under does not change.
  5. Every `DecisionResult` that `decide` builds carries `run=found` and `shadow`, including the
     refused and unreadable ones.

- [ ] **Step 4: Run them to see them pass,** then `uv run pytest -m core` and
  `uv run pytest tests/test_caps_together.py tests/test_policy_reasons.py -q`.

- [ ] **Step 5: Commit.** `git commit -s -m "A decision links into the run of the decisions it follows, before any provider runs"`.

### Task 5: The decide routes and `mendari mcp` take `after`

**Files:**
- Modify: `src/mendari/server/decide_routes.py`, `src/mendari/mcp.py`
- Test: `tests/test_run_routes.py` (new), `tests/test_two_organizations.py`, `tests/test_mcp.py`

**Interfaces:**
- Consumes: `Decision.decide(..., after=...)` and `decide_fhir(..., after=...)` (Task 4).
- Produces: `_after(request: Request, after: list[str] | None) -> list[str]`. It returns the
  query's values, then the comma-separated values of the header `X-Mendari-After`. `named` does
  the rest.
  - The routes take `after: Annotated[list[str] | None, Query()] = None` on
    `POST /api/agents/{namespace}/{name}/decide` and `.../fhir/decide`.
  - The MCP `decide` tool's schema gains `"after": {"type": "array", "items": {"type": "string"}, "maxItems": 16}`.

- [ ] **Step 1: Write the failing tests.**

```python
def test_decide_takes_after_by_query_and_by_header_together(): ...
def test_decide_after_an_unknown_decision_is_404_and_records_nothing(): ...   # {"detail": "unknown decision <id>"}
def test_decide_after_decisions_of_two_runs_is_409(): ...
def test_decide_after_17_decisions_is_422(): ...
def test_a_shadow_decide_after_a_live_decision_is_409(): ...
def test_fhir_decide_takes_after(): ...
# tests/test_two_organizations.py
def test_after_another_organizations_decision_is_refused_as_an_unknown_one_is(): ...   # Review Focus 1: same status, same body but the id, nothing recorded
# tests/test_mcp.py
def test_the_decide_tool_links_a_decision_after_another(): ...
```

- [ ] **Step 2: Run them to see them fail.**

- [ ] **Step 3: Implement.** Add this paragraph to the end of `decide`'s docstring, word for word:

  > Pass `?after=<decision id>` (repeat it for a step that joins branches) or the header
  > `X-Mendari-After: <id>,<id>` to link this decision into the workflow run of the decisions it
  > follows (ADR-0030). It is never more automated than the run before it: while an earlier
  > decision waits for a person, was blocked or was made by another version of the agent, AUTO
  > becomes HUMAN_REVIEW and `reasons` says which. `run` in the answer says what was read. An
  > id that is unknown, another organization's or another agent's is a `404`; ids of two runs,
  > or a live decision and a shadow one, a `409`; more than 16 ids, or a run already holding
  > 200 decisions, a `422`.

  `$decide` takes `after` in W2, beside `point`: both are entries of its `Parameters`.

- [ ] **Step 4: Run them to see them pass,** then `uv run pytest tests/test_server.py tests/test_mcp.py -q`.

- [ ] **Step 5: Commit.** `git commit -s -m "The decide routes and the MCP tool take after, by query or header"`.

### Task 6: A FHIR Task names its run

**Files:**
- Modify: `src/mendari/standards/fhir.py` (`RUN_ID_SYSTEM`), `src/mendari/standards/task_fhir.py`
  (`_version`), `src/mendari/standards/terminology.py` (a NamingSystem `run-id` beside
  `decision-id`)
- Test: `tests/test_task_fhir.py`, `tests/fixtures/fhir/task-versions.json`,
  `tests/test_terminology.py` (`PINNED`)

**Interfaces:**
- Produces: `RUN_ID_SYSTEM = "https://mendari.co/fhir/NamingSystem/run-id"`. Every Task gains
  `"groupIdentifier": {"system": RUN_ID_SYSTEM, "value": <run id>}`, where the run id is
  `record["run"]["id"]` or, without one, the decision's own id.

- [ ] **Step 1: Write the failing tests.**

```python
def test_a_task_names_its_run_by_group_identifier(): ...   # unlinked: own id; linked: the run's id
def test_the_run_id_naming_system_is_served(): ...         # GET /fhir/NamingSystem/run-id
```

- [ ] **Step 2: Run them to see them fail.**

- [ ] **Step 3: Implement the change, and refresh the pinned rendering.**
  - Render `task_versions(chain_item(), BASE)` into `tests/fixtures/fhir/task-versions.json`
    (indent 2, a trailing newline).
  - Check that `git diff` shows only `groupIdentifier` added to each version.
  - Update `PINNED` in `tests/test_terminology.py` from its failure's printout.

- [ ] **Step 4: Run them to see them pass.** Run
  `uv run pytest tests/test_task_fhir.py tests/test_terminology.py tests/test_fhir_*.py -q`.

- [ ] **Step 5: Commit.** `git commit -s -m "A FHIR Task names its workflow run (groupIdentifier)"`.

### Task 7: `GET /api/runs/{run_id}`

**Files:**
- Modify: `src/mendari/server/audit_routes.py`, beside `audit_record`
- Test: `tests/test_run_routes.py`, `tests/test_two_organizations.py`

**Interfaces:**
- Consumes: `AuditStore.run` (Task 3).
- Produces: the route `GET /api/runs/{run_id}`, tagged "Decisions", with summary "Read a workflow
  run". It returns what `run` returns, and `404 {"detail": f"unknown run {run_id}"}` when that is
  None. Reading it takes the permission `read` (the catch-all GET rule).

- [ ] **Step 1: Write the failing tests.**

```python
def test_a_run_reads_its_decisions_in_the_order_made(): ...
def test_an_unknown_run_is_404(): ...
def test_a_run_holds_no_input_and_no_record(): ...
# tests/test_two_organizations.py
def test_another_organizations_run_is_404_as_an_unknown_one_is(): ...
```

- [ ] **Steps 2 to 5:** fail, implement, pass, then `git commit -s -m "GET /api/runs/{id}: a run's decisions, ids and states only"`.

### Task 8: The console's run page, and the context a reviewer sees

**Files:**
- Create: `src/mendari/dashboard/run.js`
- Modify:
  - `src/mendari/dashboard/main.js`: `import "./run.js"`.
  - `src/mendari/dashboard/skeleton.js`: a `run` entry.
  - `src/mendari/dashboard/ui.js`: `export function runContext(run)`.
  - `src/mendari/dashboard/review.js`: in `reviewCard`, between the title row and `inputView`.
  - `src/mendari/dashboard/audit.js`: in the drawer, after the time and id line.
  - `src/mendari/dashboard/style.css`: `.run-steps` and `.run-context`, tokens only.
- Test: `tests/browser/test_dashboard.py`, `tests/test_dashboard_contrast.py`

**Interfaces:**
- Consumes: `GET /api/runs/{id}` (Task 7), and `record.run` in `/api/audit/{id}` and in queue
  items (Task 3).
- Produces:
  - **`views.run`**, at `#run/<id>`, with `views.run.agentless = true`.
    - It shows the heading "Workflow run" and an ordered list of the run's decisions, each with:
      - `outcomeBadge(outcome)`;
      - its time;
      - its state: "Waits for a person", "Confirmed by {reviewer}", "Overridden by {reviewer}",
        "Automated" or "Blocked";
      - a link to `#audit/<id>` showing the short id.
    - An unknown run shows the router's error state.
  - **`runContext(run)`.**
    - For a decision with `record.run`, it returns:
      `<p class="run-context">Part of a <a href="#run/{id}">workflow run</a>, after {links}.</p>`.
      Here `{links}` are `<a href="#audit/{id}">{id[:8]}</a>`, joined by ", ".
    - It returns `""` without `record.run`.

- [ ] **Step 1: Write the failing browser tests.** Each links decisions of
  `mendari-test/triage` on `live_server`.

```python
def test_a_run_page_lists_its_decisions_in_the_order_made(page): ...
def test_a_review_card_names_the_earlier_decision_it_waits_on(page): ...
def test_a_record_drawer_links_to_its_run(page): ...
```

- [ ] **Step 2: Run them to see them fail.** Run
  `uv run pytest -m browser tests/browser/test_dashboard.py -k run -q`.

- [ ] **Step 3: Implement,** copying `monitoring.js` for the view's shape.

- [ ] **Step 4: Run them to see them pass,** then `uv run pytest -m browser -q` and
  `uv run pytest tests/test_dashboard_contrast.py -q`.

- [ ] **Step 5: Commit.** `git commit -s -m "The console shows a workflow run, and a reviewer sees what came before"`.

### Task 9: What a linked decision costs

**Files:**
- Modify: `tests/test_round_trips.py` (`SCENARIOS`, the linked request),
  `tests/baselines/round_trips.json`
- Test: `tests/test_round_trips.py`

**Interfaces:**
- Consumes: the decide route with `after` (Task 5).
- Produces: three scenarios, each measured on a decision that follows one made (unmeasured)
  before it:
  - `decide-after/open/off/AUTO`, after an AUTO decision;
  - `decide-after/open/off/HUMAN_REVIEW`, after a pending one, so the decision is capped;
  - `decide-after/signed-in/encrypt/HUMAN_REVIEW`.

- [ ] **Step 1: Write the failing test.**

```python
def test_a_linked_decision_costs_one_read_session_more_and_nothing_under_the_lock():
    held = baseline()["scenarios"]
    for outcome in ("AUTO", "HUMAN_REVIEW"):
        plain, linked = held[f"decide/open/off/{outcome}"], held[f"decide-after/open/off/{outcome}"]
        assert linked["sessions"] == plain["sessions"] + 1
        assert linked["exclusive_sessions"] == plain["exclusive_sessions"]
        assert linked["statements_under_lock"] == plain["statements_under_lock"]
```

- [ ] **Step 2: Write the baselines.** Run
  `MENDARI_ROUND_TRIPS=update uv run pytest tests/test_round_trips.py -n0` on Mendari's own
  Postgres container. Then `git diff tests/baselines/round_trips.json` must show only the three
  added lines: the 13 existing scenarios do not move.

- [ ] **Step 3: Check every measure.**
  - `uv run pytest tests/test_round_trips.py`, direct and pooled (`MENDARI_TEST_POOLER_URL`).
  - `MENDARI_LOCK_RATCHET=check uv run pytest -n 6`, with no new site under the lock.
  - `uv run python scripts/bench_chain.py --check tests/baselines/bench_chain.json`.

- [ ] **Step 4: Commit.** `git commit -s -m "A linked decision costs one read session more, and nothing under the lock"`.

### Task 10: The decision record and the documents

**Files:**
- Create: `docs/decisions/ADR-0030-a-workflow-run-links-decisions.md` (check the number is free
  on main), `src/mendari/dashboard/snippets/runs.sh`
- Modify:
  - `docs/decisions/README.md`: its index of decisions.
  - `docs/guides/api.md`: a section `## Workflow runs` after `## Quickstart in three calls`.
  - `docs/spec/agent-manifest.md` §12: one sentence on a linked decision's `run` and a shadow
    decision's `shadow`.
  - `CLAUDE.md`: a rule, "**A workflow run only lowers automation** (ADR-0030)", beside "Policy
    only lowers automation".
  - `CHANGELOG.md`: an "Unreleased" section.

**Interfaces:** none new.

- [ ] **Step 1: Write the ADR.**
  - **Status:** Accepted, with the date of merging.
  - **Context:** spec §1's one decision; the two poor shapes from the design's "Where it stands".
  - **Decision:** the link, the run, the refusals, the record and columns, shadow runs, the run
    cap (on its own terms, step 7's behaviour), `GET /api/runs/{id}`, `groupIdentifier`, and the
    limits.
  - **Consequences:** mark 3; an older release is refused; unlinked decisions unchanged; the root
    decision's own page gets no run link until the Runs view (a later wave).
  - **Alternatives:** the design's B and C, a caller's id as a run id, and "case" as the word.

- [ ] **Step 2: Write the guide section** with the example from `runs.sh`: decide, decide again
  with `after`, read the run. Then check it with
  `uv run python scripts/check_doc_snippets.py`.

- [ ] **Step 3: Run the documentation tests** (`uv run pytest tests -k "doc or adr or vocabulary" -q`)
  and `uv run python scripts/check_doc_snippets.py`, then commit:
  `git commit -s -m "ADR-0030 and the guide: a workflow run links decisions"`.

### Task 11: Ready to release (0.3.0)

Do this once the two independent reviews are clean, on the same branch.

**Files:**
- **The version:** `pyproject.toml`, `src/mendari/__init__.py`, `uv.lock`, docker-compose's five
  images, the README's status line, the CI guide's six action pins and its
  `mendari-hq/mendari@v0.3.0` (`tests/test_ci_scaffold.py`), and the site install guide's image
  tag.
- **The changelog:** `CHANGELOG.md` ("Unreleased" becomes "0.3.0").
- **The terminology pin:** `PINNED` in `tests/test_terminology.py`.
- **The older releases:**
  - `tests/support/older.py`: `RELEASES` gains 0.2.2, with its wheel's file name, address,
    sha256 and upload time from `https://pypi.org/pypi/mendari/0.2.2/json`, and
    `mark="mendari-engine/2"`.
  - Every text that names the older releases: the docstring of `tests/test_older_releases.py`,
    `pyproject.toml`'s marker lines, `ci.yml`'s `older-releases` comment, and `CLAUDE.md`'s
    commands.

**Steps:**

- [ ] **Step 1: Make the version changes.** Then run `uv run pytest -n 6` on SQLite and on
  Postgres.
- [ ] **Step 2: Run the older releases.** `uv run pytest -m older`, on SQLite and with
  `MENDARI_TEST_DATABASE_URL`. 0.1.2, 0.2.0, 0.2.1 and 0.2.2 are each refused once the database
  is at `/3`. `AT_THIS_MARK` is empty until a release writes `/3`, so its two tests are skipped;
  say so in the release notes.
- [ ] **Step 3: Check the pin.** Run `MENDARI_WRITE_PIN=1 uv run pytest -n 6`; then
  `git diff tests/pins/` must be empty.
- [ ] **Step 4: Run the rest:**
  - `uv run pytest -m browser`
  - `MENDARI_SITE_E2E=1 uv run pytest tests/test_site_e2e.py -n0 -p no:cacheprovider` (the
    one-machine install, migrating to `/3`)
  - `uv run python scripts/check_doc_snippets.py`
  - `uv run ruff check src tests scripts`, `uv run ruff format --check src tests scripts`,
    `uv run mypy src tests`, `uv run lint-imports`
- [ ] **Step 5: Commit.** `git commit -s -m "0.3.0: workflow runs"`, push, and see every check
  green. The merge and the release wait for the owner's go.
