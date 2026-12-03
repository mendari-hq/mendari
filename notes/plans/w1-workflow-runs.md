# W1: Workflow runs Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A decide call can name the decisions it follows (`after=<decision id>`). Mendari links
them into a workflow run, keeps the run in the audit chain, caps automation while anything earlier
in the run is unsettled, and shows the run through the API, FHIR and the console.

**Architecture:** The rules are pure functions in a new gate module, `core/runs.py`. The cap is
step 9 of `apply_policy`, made with step 7's own `lowered`. The store reads a run in one read
session from four new columns of `decisions`, behind the engine's mark `mendari-engine/3`
(ADR-0028). A decision that names no `after` changes in three ways only:
- its row carries its agent's digest (and, for a shadow decision, the outcome it was held from);
- its FHIR Task names its run;
- a read of it says how many decisions follow it.

Its record and hash, its round trips and its service request don't change.

**Tech Stack:** Python 3.11 to 3.13, uv, pydantic v2, FastAPI, SQLite and Postgres, the ES-module
dashboard (no build step), pytest with Playwright for the browser suite, mutmut.

**Spec:** `notes/workflows.md` (approved 2026-12-03). Read it whole: §1, §2, the W1 part of §5, §6,
"Waves, and their order", and "Refined in W1's plan".

**Review:** an independent design review of this plan's first draft found 29 points (2 High, 10
Medium, 11 Low, 6 Nit), all taken here. Its report:
`handoff/w1-plan-review/REPORT.md` in the lead's working notes, outside the repository; its finding ids (H1,
M4, L7...) are cited where a step answers one.

## Global Constraints

- **When it starts.** Once 0.2.2 (#395) and the test measures (#397) are both merged into main, on
  a branch `eng/w1-workflow-runs` from main. Task 11 also needs 0.2.2 on PyPI. Every file and line
  named here was read on 0.2.2's branch and #397's: read each again on main before changing it.
- **Spec version.** Stays `"0.4"`. W1 changes no manifest.
- **Policy only lowers automation.** The run cap turns AUTO into HUMAN_REVIEW and nothing else.
  Nothing lifts it, governance included, and no manifest switches it off.
- **Unlinked decisions are untouched** but for the three changes in the Architecture above: their
  record keys, record hash, statements, round trips and service request stay as they are.
- **Nothing is dropped silently.** Every route that decides either takes `after` and shadow mode
  or refuses them with a `422`. A malformed or empty `after` is refused, never read as no link.
- **Limits:**
  - `MAX_AFTER = 16`: the ids one call may name.
  - `MAX_RUN = 200`: the decisions one run may hold, checked when a decision is linked.
  - `MAX_SAID = 3`: the earlier decisions of each kind a reason names, before "and N more".
- **Words.**
  - It is a "workflow run", never a "case": "case" is one input to decide. Reasons say "workflow
    run" in full, since "runs" already means ADR-0024's repeated runs.
  - A short id is the first 8 characters of a decision id.
- **The order of a run.** No decision ever comes before one it follows. The rest are ordered by
  `(created_at, id)`. `created_at` is each instance's own clock, at millisecond resolution, so it
  is never the only order (M1).
- **No PHI, ever.** Run views, reasons and reports carry ids and states only.
- **Credentials (ADR-0004).** A scoped credential reads no audit. It reads a run through FHIR
  (`Task?group-identifier=`, scope `system/Task.s`), not through `GET /api/runs/{id}`.
- **ADR-0028.**
  - The table change raises the engine's mark to `mendari-engine/3`, with its migration, its pin
    (`tests/pins/mendari-engine-3.json`) and the older-releases tests.
  - The registry's mark stays `/2`.
- **The E0 measures hold.**
  - Branch coverage floors only rise.
  - The gate code is `core/policy.py`, `core/spec.py` and now `core/runs.py`. It keeps a mutation
    score of 100%, any equivalent recorded with its reason.
  - It keeps the shape the measure's rules hold: plain data at module level, no `if`, `try` or
    `with` outside a function, no `def` or `class` inside one, no decorator but a bare
    `@classmethod`.
- **Commits.** `git commit -s`, small, pushed as you go. Never rebase or force-push.
- **After the last task.**
  - Two independent reviews, and every finding fixed and re-checked until clean.
  - CI green on every check.
  - Merging deploys W1 and migrates the hosted database to `/3` (`MENDARI_MIGRATE=on`), so the
    merge waits for the owner's go, and so does the release.

## Review Focus

These are the six conditions most likely to bite a caller. Each has its test in the task that owns
it.

1. **Another organization's decision named in `after`.** It must be refused exactly as an unknown
   id is: the same status, the same body but for the id, and nothing recorded or charged.
   (Task 5)
2. **An `after` that is sent where it isn't taken, or is sent empty or malformed.** It must be a
   `422` before anything is decided. Otherwise a caller believes a step is capped when it isn't
   (H2). (Tasks 1, 5)
3. **A review that lands while the next step is deciding.** The decision keeps what it read, and
   the cap errs toward a person. (Task 4)
4. **`verify` on an intact chain must never report a break.** That includes steps in the same
   millisecond, two instances whose clocks differ, a checkpoint between two steps, and a store not
   yet migrated (H1). (Task 3)
5. **A deploy between two steps.** The later step goes to a person, naming the earlier one. (Task 4)
6. **A run at its limits:**
   - 200 decisions in the run;
   - a ladder of links that would make a naive walk exponential;
   - reasons bounded to `MAX_SAID` per kind;
   - a full run answers `422`, never `404` (M4).

   (Tasks 1, 3, 4)

---

### Task 1: The run's rules (`core/runs.py`)

**Files:**
- Create: `src/mendari/core/runs.py`, `tests/test_runs.py`.
- Modify:
  - `src/mendari/errors.py`: two classes.
  - `src/mendari/server/errors.py`: `_STATUS`.
  - `pyproject.toml`: `[tool.mutmut]`'s `only_mutate`, and its test selection.
  - `tests/test_mutation_score.py`: `GATE`.
  - `tests/test_gate_constants.py`: `MODULES` and the tables it pins.
  - `tests/conftest.py`: the files `-m core` runs.
  - Every text that says the gate code is two modules: the rule in `CLAUDE.md`, the comment in
    `ci.yml`, `scripts/check_mutants.py` (its docstring and its summary line), and
    `tests/baselines/mutation.json`'s `about` (M6).

**Interfaces:**
- Consumes: `Outcome` (`mendari.core.spec`); `MendariError` and `AgentNotFoundError`
  (`mendari.errors`).
- Produces:
  - **Constants:** `MAX_AFTER = 16`, `MAX_RUN = 200`, `MAX_SAID = 3`; `SETTLED = "settled"`,
    `WAITS = "waits"`, `BLOCKED = "blocked"`, `SAME = "same"`, `OTHER = "other"`; and
    `DECISION_ID`, the compiled pattern of a lowercase UUID 4.
  - **Reasons**, each `.format(id=...)` with a short id:
    - `RUN_WAITS = "an earlier decision in its workflow run ({id}) waits for a person"`
    - `RUN_BLOCKED = "an earlier decision in its workflow run ({id}) was blocked"`
    - `RUN_OTHER_VERSION = "an earlier decision in its workflow run ({id}) was made by another version of the agent"`
    - `RUN_MORE = "and {n} more earlier decisions in its workflow run {what}"`, where `{what}` is
      `"wait for a person"`, `"were blocked"` or `"were made by another version of the agent"`.
  - **`@dataclass(frozen=True) class RunRow`:** `id: str`, `created_at: str`, `outcome: Outcome`,
    `review_status: str`, `digest: str`, `after: tuple[str, ...]`, `held_from: Outcome | None`.
    `held_from` is the outcome a shadow decision was held from. It is None for a live decision,
    and for any decision recorded before 0.3.0.
  - **`@dataclass(frozen=True) class Upstream`:** `id: str`, `state: str`, `version: str`, and
    `to_dict()`.
  - **`@dataclass(frozen=True) class RunLink`:** `id: str` (the run's: its first decision's),
    `after: tuple[str, ...]` and `upstream: tuple[Upstream, ...]`. It has
    `to_dict() -> {"id", "after", "upstream": [...]}` and the classmethod `from_dict`.
  - **Functions:**
    - `named(after: Sequence[str]) -> tuple[str, ...]`
    - `ordered(rows: Sequence[RunRow]) -> list[RunRow]`
    - `state_of(row: RunRow, *, shadow: bool) -> str`
    - `link(after: tuple[str, ...], run: str, rows: Sequence[RunRow], *, digest: str, shadow: bool) -> RunLink`
    - `run_caps(found: RunLink) -> tuple[str, ...]`
  - **Errors:** `class RunConflict(MendariError)` (`409`) and `class RunRefused(MendariError)`
    (`422`).

- [ ] **Step 1: Write the failing tests in `tests/test_runs.py`.**

```python
A, B, C = (str(uuid.uuid4()) for _ in range(3))

def test_named_keeps_the_first_of_each_id_in_order():
    assert runs.named([f" {A} ", B, A]) == (A, B)

@pytest.mark.parametrize("bad", ["", " ", "x", A.upper(), A + "0", "../etc"])
def test_named_refuses_an_empty_or_malformed_id_and_never_echoes_it(bad):   # H2, L5
    with pytest.raises(RunRefused) as refused:
        runs.named([bad])
    assert bad.strip() == "" or bad not in str(refused.value)

def test_named_refuses_more_than_16_ids(): ...

def test_ordered_never_puts_a_decision_before_one_it_follows():              # M1
    # equal created_at everywhere; and a later step stamped earlier than its upstream

def test_link_walks_a_ladder_of_200_in_linear_visits(): ...                  # M4: each row after up to 16 before it; count visits ≤ rows + edges
def test_link_refuses_a_full_run_before_looking_up_any_id(): ...              # M4: RunRefused, never AgentNotFoundError
def test_link_takes_every_decision_it_follows_and_no_other_branch(): ...
def test_link_marks_another_digest_as_another_version(): ...
def test_link_refuses_a_live_decision_after_a_shadow_one_and_the_reverse(): ...

@pytest.mark.parametrize(("outcome", "review", "held_from", "in_shadow", "state"), [
    (AUTO, "not_required", None, False, "settled"),
    (HUMAN_REVIEW, "pending", None, False, "waits"),
    (ABSTAIN, "pending", None, False, "waits"),
    (HUMAN_REVIEW, "resolved", None, False, "settled"),
    (ABSTAIN, "resolved", None, False, "settled"),
    (BLOCK, "not_required", None, False, "blocked"),
    (HUMAN_REVIEW, "pending", AUTO, True, "settled"),          # shadow mode alone held it
    (HUMAN_REVIEW, "pending", HUMAN_REVIEW, True, "waits"),    # it would have gone to a person live too
    (HUMAN_REVIEW, "pending", AUTO, False, "waits"),           # L9: never settled for a live call
])
def test_the_state_the_run_cap_reads(outcome, review, held_from, in_shadow, state): ...

def test_run_caps_name_three_of_each_kind_then_how_many_more():               # M4
    # 5 waiting, 1 blocked of another digest:
    # the 3 oldest waiting by short id, "and 2 more earlier decisions in its workflow run wait for a person",
    # the blocked one, then it again for another version
def test_run_caps_are_empty_when_every_earlier_decision_is_settled_and_the_same_version(): ...
def test_a_run_link_reads_back_from_its_dict(): ...
```

- [ ] **Step 2: Run the tests.** Run `uv run pytest tests/test_runs.py -q`. Expected: the import
  of `mendari.core.runs` fails.

- [ ] **Step 3: Implement `core/runs.py`.**
  - **`named`** strips each value and keeps the first of each.
    - It refuses an empty one with `RunRefused("after names an empty decision id")`.
    - It refuses one that isn't a `DECISION_ID` with
      `RunRefused("after names something that is not a decision id")`. Neither repeats the value.
    - Past 16 ids it raises `RunRefused(f"after names {n} decisions, more than {MAX_AFTER}")`.
  - **`ordered`** sorts topologically over each row's `after`, taking among the rows that are
    ready the least `(created_at, id)`. An id outside `rows` is ignored.
  - **`state_of`** is the table above.
  - **`link`** works in this order:
    1. **The limit, first.** At `len(rows) >= MAX_RUN` it raises
       `RunRefused(f"workflow run {run[:8]} holds {MAX_RUN} decisions, the most one run holds")`.
    2. **The named ids.** One missing from `rows` raises `AgentNotFoundError(f"unknown decision {id}")`.
    3. **Shadow mode.** A named row whose shadow-ness (`held_from is not None`) differs from the
       call's raises
       `RunConflict("a live decision cannot follow a shadow decision, nor a shadow decision a live one")`.
    4. **The walk** back through `after` keeps a set of what it has seen, so it is linear. Each
       decision reached becomes an `Upstream`, in `ordered` order.
  - **`run_caps`** gives, per kind (waits, blocked, another version, in that order), the first
    `MAX_SAID` decisions of that kind in run order, then `RUN_MORE` when more remain.
  - **Elsewhere:**
    - `RunConflict: 409` and `RunRefused: 422` go into `_STATUS`.
    - `core/runs.py` and `tests/test_runs.py` join the mutation measure: `only_mutate`, the test
      selection, `GATE` and `MODULES`.
    - The pinned tables of `tests/test_gate_constants.py` take the new module's values and
      classes.
    - `tests/test_runs.py` joins `-m core`.

- [ ] **Step 4: Run the tests again, then the measures.**
  - `uv run pytest tests/test_runs.py tests/test_gate_constants.py tests/test_mutation_score.py -q`
    passes.
  - Then run mutmut as CI's job runs it, and
    `uv run python scripts/check_mutants.py --budget 600 --base origin/main`. It must exit 0 at
    100.00%.

- [ ] **Step 5: Commit.** `git commit -s -m "A workflow run's rules: its order, what an earlier decision's state is, and what the run cap says"`.

### Task 2: Step 9, the run cap (`core/policy.py`)

**Files:**
- Modify: `src/mendari/core/policy.py` (`apply_policy`, `PolicyInputs`, the module docstring), and
  the pinned defaults in `tests/test_gate_constants.py`.
- Test: `tests/test_policy.py`, `tests/test_caps_together.py`.

**Interfaces:**
- Consumes: `lowered` (step 7's, unchanged), and `run_caps`'s output (Task 1).
- Produces:
  - `apply_policy(..., actions: Sequence[str] = (), workflow_run: Sequence[str] = ()) -> PolicyResult`.
  - `PolicyInputs.workflow_run: Sequence[str] = ()`, which `apply` passes on (L2: never `run`).

- [ ] **Step 1: Write the failing tests.**

```python
WAITS = "an earlier decision in its workflow run (aaaaaaaa) waits for a person"

def test_the_run_cap_turns_auto_into_human_review_saying_a_person_decides():
    result = apply_policy(manifest, confident, {}, workflow_run=(WAITS,))
    assert result.outcome is Outcome.HUMAN_REVIEW
    assert result.reasons[-1] == f"{WAITS}; a person decides"
def test_the_run_cap_keeps_an_outcome_already_going_to_a_person_and_adds_its_reason(): ...
def test_the_run_cap_leaves_a_block_standing_with_its_reason_as_a_note(): ...   # reasons[-1] == WAITS
def test_the_run_cap_comes_after_the_actions_cap(): ...
def test_no_governance_approval_lifts_the_run_cap(): ...
def test_policy_inputs_carry_the_run_cap_to_a_replay(): ...
```

  In `tests/test_caps_together.py`, every cap together puts the run cap's reason last. The
  property tests that hold "no combination raises an outcome" also draw `workflow_run` (L9).

- [ ] **Step 2: Run the tests.** Run
  `uv run pytest tests/test_policy.py tests/test_caps_together.py -q`. Expected: unexpected
  keyword argument `workflow_run`.

- [ ] **Step 3: Implement.**
  - `apply_policy` returns `lowered(_action_capped(lowered(decided, caps), actions), workflow_run)`.
  - The module docstring:
    - step 8 is no longer "last";
    - "Steps 3 to 8" becomes "Steps 3 to 9", and "all eight" becomes "all nine";
    - step 9 says: the run cap (ADR-0030), last. An earlier decision in the workflow run that
      waits for a person, was blocked, or was made by another version of the agent turns AUTO into
      HUMAN_REVIEW, as step 7's caps do. Nothing lifts it.

- [ ] **Step 4: Run the tests again, then the measures as in Task 1, Step 4.**

- [ ] **Step 5: Commit.** `git commit -s -m "Step 9: a decision is never more automated than the workflow run before it"`.

### Task 3: Mark 3, with the run in the record, the columns and `verify`

**Files:**
- Create: `src/mendari/core/audit/_runs.py`, `tests/test_run_store.py`,
  `tests/test_run_verify.py`, and `tests/pins/mendari-engine-3.json` (written in Step 6).
- Modify:
  - `src/mendari/core/decision.py`: `DecisionResult`, `to_dict`.
  - `src/mendari/core/audit/_schema.py`: `ENGINE_SCHEMA`, `_TABLES`, `_migrate`, and the comment
    at `:250`.
  - `src/mendari/core/audit/_decisions.py`: the INSERT, `_row`, and `get`/`item` gain
    `followed_by`.
  - `src/mendari/core/audit/_review.py`: queue items gain `followed_by`.
  - `src/mendari/core/audit/_verify.py`.
  - `src/mendari/core/audit/__init__.py`: `AuditStore` gains `_Runs`.
  - `src/mendari/core/db.py`: the comment at `:16`, and `migration_waited` names the table it
    waited for (M5).
  - `pyproject.toml`: the import layers, with `_runs` in the top layer.
  - Tests:
    - `tests/support/released.py` (`downgrade` takes a mark);
    - `tests/support/writer_pin.py` (the declared vocabularies);
    - `tests/test_writer_pin.py` (every released mark's pin);
    - `tests/conftest.py` (`-m core`);
    - the tests that name the mark: `tests/test_migrate.py`, `tests/test_schema_baseline.py`,
      `tests/test_writer_fence.py` (its "newer release" becomes `/4`), `tests/test_deploy.py`,
      `tests/test_site_e2e.py`.
  - Docs: `CLAUDE.md:77`, `docs/operations/upgrades.md`, `docs/operations/incident-runbook.md`.

**Interfaces:**
- Consumes: `RunRow`, `RunLink`, `link`, `ordered`, `MAX_RUN`, `RunConflict` (Task 1).
- Produces:
  - **`DecisionResult`** gains `run: RunLink | None = None` and `held_from: Outcome | None = None`.
    `to_dict` (and so `to_record`) gains `"run": run.to_dict()` and
    `"shadow": {"held_from": held_from.value}`, each only when set (N2).
  - **Columns** `decisions.run_id`, `after_ids` (a JSON list), `agent_digest` (every new decision)
    and `held_from`. The index:
    `CREATE INDEX IF NOT EXISTS decisions_run ON decisions (run_id) WHERE run_id IS NOT NULL` (M5,
    N3).
  - **`AuditStore.run_rows(after: tuple[str, ...], *, agent_id: str) -> tuple[str, list[RunRow]]`**
  - **`AuditStore.run(decision_id: str) -> dict[str, Any] | None`.** Given the id of any decision
    in a run, it answers the whole run (M3).
    - The answer is `{"id": <the run's id>, "agent_id", "shadow": bool, "decisions": [...]}`.
    - The decisions come in `ordered` order. Each has exactly `id`, `created_at`, `agent_version`,
      `outcome`, `recommendation`, `priority`, `review_status`, `final_label`, `human_override`,
      `reviewer`, `resolved_at`, `after` (a list) and `held_from` (M2).
    - It answers None when the decision is not in this organization.
  - **Items' `followed_by`.** The items of `get`, `item` and the queue gain `followed_by: n` when n
    decisions follow them in their run (M9). The parsed `after_ids` and the other three columns
    are in items too (L7).

- [ ] **Step 1: Write the failing tests.** They run on SQLite and Postgres (`db_target`).

```python
# tests/test_run_store.py
def test_a_decision_without_a_run_records_as_before(): ...           # record keys == 0.2.2's for the same result; run_id, after_ids NULL; agent_digest set
def test_a_linked_decision_keeps_its_run_in_its_record_and_columns(): ...
def test_a_shadow_decision_keeps_the_outcome_it_was_held_from(): ...  # record shadow.held_from == column held_from
def test_run_rows_reads_from_columns_in_one_read_session(): ...       # one snapshot, two statements; a third only for rows made before 0.3.0
def test_run_rows_answers_unknown_another_organizations_and_another_agents_alike(): ...
def test_run_rows_refuses_ids_of_two_runs(): ...                      # RunConflict("after names decisions of two workflow runs; a decision joins one run")
def test_a_run_reads_whole_from_any_of_its_decisions(): ...           # the first's id, a member's id: the same answer
def test_a_run_reads_in_order_with_ids_and_states_only(): ...         # no record, no input; equal created_at in the order linked
def test_a_store_not_yet_migrated_reads_a_decision_as_a_run_of_one(): ...   # make_released at /2
def test_items_say_how_many_decisions_follow_them(): ...              # get, item, the queue: followed_by
def test_a_decision_recorded_at_mark_2_joins_a_run_once_migrated(): ...     # L6: its digest read from its record
# tests/test_run_verify.py
def test_verify_holds_the_run_columns_to_the_record(): ...
def test_verify_breaks_on_after_naming_another_run_agent_or_organization(): ...
def test_verify_passes_linked_decisions_with_one_created_at(): ...    # H1
def test_verify_passes_a_later_decision_stamped_earlier(): ...        # H1
def test_verify_from_a_checkpoint_between_two_steps_passes(): ...     # H1
def test_verify_of_a_store_not_yet_migrated_passes(): ...             # H1
# tests/test_migrate.py
def test_a_store_taken_back_to_mark_2_has_the_catalog_the_mark_2_pin_holds(): ...   # SQLite
def test_a_store_at_mark_2_migrates_to_3_and_matches_a_new_store(): ...             # both backends
def test_migrate_check_says_2_would_be_migrated_to_3(): ...           # "mendari-engine: /2, would be migrated to /3"
```

- [ ] **Step 2: Run the tests.** Run
  `uv run pytest tests/test_run_store.py tests/test_run_verify.py tests/test_migrate.py -q`.
  Expected: failures on the missing columns and methods.

- [ ] **Step 3: The schema and the migration.**
  - `ENGINE_SCHEMA` gets `version=3`.
  - The four columns go last in `decisions` ("last, where a migration adds it"), and the index
    goes into the schema's DDL.
  - `_migrate`'s step "2 to 3: a decision's workflow run (ADR-0030)" is four
    `ALTER TABLE decisions ADD COLUMN ... TEXT`. The index comes from the DDL, as `monitor_days`
    did in 1 to 2.
  - `_Decisions.record` writes `agent_digest` for every decision, `held_from` for a shadow one, and
    `run_id` and `after_ids` for a linked one.
  - `_row` parses `after_ids` into a list.

- [ ] **Step 4: The reads and `verify`.**
  - **`run_rows`**, in one `snapshot`, under `_scope()`:
    1. It reads the named rows (`id`, `run_id`, `agent_id`). One missing, or of another agent,
       raises `AgentNotFoundError(f"unknown decision {id}")`. Ids of two runs raise the
       `RunConflict` above.
    2. It reads the run's rows from the columns, `WHERE (id = ? OR run_id = ?) LIMIT MAX_RUN + 1`.
    3. Only for rows whose `agent_digest` is NULL (made before 0.3.0), it reads their records for
       the digest.
  - **`run`** resolves the decision's run (`run_id`, or its own id) and reads the same way, with
    the same `LIMIT`. On a store whose mark is below 3 (the store's found version), the decision is
    a run of one.
  - **`followed_by`** is one statement per read or page:
    `SELECT run_id, COUNT(*) ... WHERE run_id IN (...) GROUP BY run_id`. It is not on the decide
    path.
  - **`verify`** (H1):
    - It holds the four columns to the record (NULL where the record has no run or no shadow
      decision), only where the store's catalog has them.
    - It holds each `after` id to a decision of the same organization, agent and run. In a full
      verification only, the named decision must be earlier in the chain: the `seq` of its
      `decision.created`, never `created_at`.
    - From a checkpoint, it reads the decisions a page's records name in `after` in the same
      batches as the page's own.

- [ ] **Step 5: The harness and the texts (M7).**
  - **`released.py`:** `downgrade(store, to)` takes the mark to go back to; today's callers keep
    `/1`. Going 3 to 2 drops the index and the four columns, then fences and marks at 2.
  - **`writer_pin.py`** declares `run.upstream[].state` (`settled`, `waits`, `blocked`),
    `run.upstream[].version` (`same`, `other`) and `shadow.held_from` (the four outcomes).
  - **`test_writer_pin.py`** compares every pin a tag holds with that tag's, not only the current
    mark's.
  - **The texts** that name the mark, including the two operations pages:
    - `upgrades.md` says what the migration holds: `ACCESS EXCLUSIVE` on `decisions` and the
      chain's lock, for four column additions and a partial index.
    - It also says how long, measured per million decisions on Postgres.

- [ ] **Step 6: Run everything, the pin first.**
  1. `MENDARI_WRITE_PIN=1 uv run pytest -n 6`, a whole run that passes, writes
     `tests/pins/mendari-engine-3.json`. Until the pin exists, every run ends failed.
  2. Then `uv run pytest -n 6` on SQLite, then with `MENDARI_TEST_DATABASE_URL`.
  3. Then `uv run pytest -m older` on both backends: 0.2.1 is now an older release, refused once
     the database is at `/3`.
  4. Then `uv run lint-imports` and `uv run mypy src tests`.

- [ ] **Step 7: Commit.** `git commit -s -m "Mark 3: a decision's workflow run, in its record, four columns and verify"`.

### Task 4: The engine links a decision (`Decision.decide`)

**Files:**
- Modify: `src/mendari/core/decision.py` (`decide`, `decide_fhir`).
- Test: `tests/test_run_decisions.py` (new, in `-m core`; decides with `mendari-test/triage` on a
  store).

**Interfaces:**
- Consumes: Tasks 1 to 3.
- Produces:
  - `Decision.decide(inputs, *, ..., shadow: bool = False, after: Sequence[str] = ()) -> DecisionResult`
  - `Decision.decide_fhir(..., shadow: bool = False, after: Sequence[str] = ())`

- [ ] **Step 1: Write the failing tests.**

```python
def test_a_decision_after_an_automated_one_can_automate(): ...
def test_a_decision_after_one_that_waits_goes_to_a_person_naming_it():
    assert later.outcome is Outcome.HUMAN_REVIEW
    assert later.reasons[-1] == f"an earlier decision in its workflow run ({first.id[:8]}) waits for a person; a person decides"
def test_once_the_earlier_decision_is_reviewed_the_next_can_automate(): ...
def test_a_decision_after_a_block_goes_to_a_person(): ...
def test_a_decision_after_another_digest_goes_to_a_person_naming_it(): ...        # Review Focus 5
def test_a_decision_joins_the_run_of_its_first_decision_through_any_member(): ...
def test_links_are_checked_before_any_provider_runs_or_any_quota_is_charged(): ...  # N5, L5
def test_a_busy_store_on_the_run_read_refuses_before_any_provider_runs(): ...      # 503 path, nothing kept
def test_a_review_landing_after_the_read_does_not_change_the_decision(): ...       # Review Focus 3
def test_a_refused_or_unreadable_input_after_one_that_waits_carries_the_reason(): ...   # L11
def test_a_shadow_run_counts_a_step_shadow_mode_alone_held_as_settled(): ...
def test_a_shadow_step_another_hold_also_held_still_waits(): ...
def test_a_live_decision_after_a_refused_shadow_one_is_a_conflict(): ...           # M2: held_from is the refused outcome
def test_under_a_pilots_hold_each_later_step_waits_behind_the_one_before(): ...     # M2: the stated limit
def test_a_run_at_200_decisions_refuses_the_next(): ...                            # Review Focus 6
def test_a_decision_without_after_is_decided_and_recorded_as_before(): ...
```

- [ ] **Step 2: Run the tests.** Expected: unexpected keyword argument `after`.

- [ ] **Step 3: Implement, in this order inside `decide`.**
  1. `named(after)` runs first.
  2. With any ids:
     - Without a store, raise `MendariError("a decision links into a workflow run only where decisions are recorded")` (N1).
     - After `check_writable()` and `ready_to_keep()`, and before the input check, the approval
       read, `admit_decision` and any provider, call
       `run_id, rows = self.store.run_rows(ids, agent_id=self.agent.id)` and
       `found = link(ids, run_id, rows, digest=self.agent.digest, shadow=shadow)`.
     - `StoreBusy` propagates.
  3. `PolicyInputs(..., workflow_run=run_caps(found))`. The refused and the unreadable results,
     built without `apply_policy`, are `lowered(..., run_caps(found))` as well (L11).
  4. `held_from` is set as follows:
     - For a shadow decision, it is the same `PolicyInputs` applied with the `hold` string as it
       would be without its shadow note. The `hold` a shadow decision is decided under doesn't
       change.
     - On the refused and unreadable paths of a shadow decision, it is the outcome itself.
     - A live decision has none.
  5. Every result `decide` builds carries `run=found` and `held_from`.
  - **On the FHIR route,** the mapping and the R4 structure check come before the links, and
    nothing is spent before them. The test names say "before any provider" (N5).
  - **A shadow pilot started in the console is an operator's hold, not shadow mode.** Under a
    pilot every step is held, so each later step waits behind the one before. A whole workflow is
    tried in shadow mode (`?shadow=true`). A pilot that reads runs is W3's. This is the stated
    limit the test above holds (M2).

- [ ] **Step 4: Run the tests again,** then `uv run pytest -m core` and
  `uv run pytest tests/test_caps_together.py tests/test_policy_reasons.py -q`.

- [ ] **Step 5: Commit.** `git commit -s -m "A decision links into its workflow run before anything is spent on it"`.

### Task 5: Every route that decides takes the links or refuses them

**Files:**
- Modify:
  - `src/mendari/server/decide_routes.py`: the helper, `DECIDES`, and the decide routes;
  - `src/mendari/server/fhir_routes.py`: `$decide`;
  - `src/mendari/server/smart_routes.py`: the launch's decide;
  - the CDS Hooks service call in `decide_routes.py`;
  - `src/mendari/mcp.py`: `_decide`, `_shown`, the tool's description.
- Test: `tests/test_run_routes.py` (new), `tests/test_two_organizations.py`, `tests/test_mcp.py`.

**Interfaces:**
- Consumes: `decide(..., after=)` and `decide_fhir(..., after=)` (Task 4).
- Produces:
  - **`links(request: Request, after: list[str] | None) -> list[str]`** returns the query's values,
    then the comma-separated values of `X-Mendari-After`.
  - **`refuse_links(request: Request) -> None`** raises `HTTPException(422, ...)` when the request
    carries `after` or shadow mode, by query or header. The message names the routes that take
    them.
  - **`DECIDES`** is a tuple of every route that decides a caller's input, each with whether it
    takes links:
    - **they take them:** `POST /api/agents/{namespace}/{name}/decide`, `.../fhir/decide`, and
      `POST /fhir/$decide`. `$decide` now takes shadow mode too: it ignored the header until now;
    - **they refuse them:** the CDS Hooks service call and the SMART launch's decide.
  - The agent store's evaluation job is no caller's decide, and takes neither.

- [ ] **Step 1: Write the failing tests.**

```python
def test_every_route_that_decides_is_in_DECIDES(): ...          # by ast over src/mendari/server: every call of decide or decide_fhir
@pytest.mark.parametrize("route", DECIDES)
def test_each_route_takes_links_or_refuses_them_before_deciding(route): ...   # H2: ?after=, X-Mendari-After, ?shadow=, X-Mendari-Shadow
def test_an_empty_after_is_refused_not_read_as_no_link(): ...    # ?after= -> 422
def test_decide_takes_after_by_query_and_by_header_together(): ...
def test_after_an_unknown_decision_is_404_and_records_and_charges_nothing(): ...
    # {"error": "AgentNotFoundError", "detail": "unknown decision <id>", "request_id": ...}  (N6)
def test_after_another_agents_decision_is_refused_as_an_unknown_one_is(): ...   # L5
def test_after_decisions_of_two_runs_is_409(): ...
def test_after_17_decisions_or_a_full_run_is_422(): ...
def test_a_shadow_decide_after_a_live_decision_is_409(): ...
def test_fhir_decide_and_the_decide_operation_take_after_and_shadow_mode(): ...
# tests/test_two_organizations.py
def test_after_another_organizations_decision_is_refused_as_an_unknown_one_is(): ...   # Review Focus 1
# tests/test_mcp.py
def test_the_decide_tool_links_a_decision_and_shows_its_run(): ...   # L1
```

- [ ] **Step 2: Run the tests.** Expected: the refusals are 200s, and `DECIDES` doesn't exist.

- [ ] **Step 3: Implement.**
  - **The routes.** Each route in `DECIDES` calls `links` or `refuse_links` first. The decide
    routes' docstrings say what `after` does, its refusals, and where its run is read.
  - **The MCP tool.**
    - `_decide` accepts `after`: an array of at most 16 strings.
    - `_shown` adds `run` when there is one.
    - The tool's description names `after`.

- [ ] **Step 4: Run the tests again,** then `uv run pytest tests/test_server.py tests/test_mcp.py tests/test_fhir_*.py -q`.

- [ ] **Step 5: Commit.** `git commit -s -m "Every route that decides takes after and shadow mode, or refuses them"`.

### Task 6: FHIR: a Task names its run, and a run is searchable

**Files:**
- Modify:
  - `src/mendari/standards/fhir.py`: `RUN_ID_SYSTEM`.
  - `src/mendari/standards/task_fhir.py`: `_version`.
  - `src/mendari/standards/terminology.py`: a NamingSystem `run-id` beside `decision-id`.
  - The Task search: `standards/search.py` and `standards/fhir_search.py`, under `system/Task.s`.
- Test:
  - `tests/test_task_fhir.py`, `tests/fixtures/fhir/task-versions.json`;
  - `tests/test_terminology.py`, whose `UNRELEASED` table holds a resource added between releases
    (L3);
  - the FHIR search tests.

**Interfaces:**
- Produces:
  - **`RUN_ID_SYSTEM = "https://mendari.co/fhir/NamingSystem/run-id"`.**
  - **Every Task gains `"groupIdentifier": {"system": RUN_ID_SYSTEM, "value": <run id>}`.** The run
    id is its record's `run.id`, or else its own id.
  - **The search `Task?group-identifier=<system>|<run id>`** returns the run's Tasks (M10). Its
    predicate is the run read's: `id = ? OR run_id = ?`. On a store not yet migrated, it is the
    Task whose id is the value.

- [ ] **Step 1: Write the failing tests.**

```python
def test_a_task_names_its_run_by_group_identifier(): ...
def test_the_run_id_naming_system_is_served(): ...
def test_a_run_is_searched_by_group_identifier_with_its_system(): ...   # another system: none
def test_a_scoped_credential_with_task_search_reads_a_run(): ...       # system/Task.s
```

- [ ] **Step 2: Run the tests.** Expected: no `groupIdentifier`; the search is a `400`.

- [ ] **Step 3: Implement,** then refresh the pinned rendering.
  - Render `task_versions(chain_item(), BASE)` into the fixture (indent 2, a trailing newline).
  - `git diff` must show only `groupIdentifier` added to each version.
  - Take `UNRELEASED`'s new hash from the test's printout.

- [ ] **Step 4: Run the tests again.** Run
  `uv run pytest tests/test_task_fhir.py tests/test_terminology.py tests/test_fhir_*.py -q`.

- [ ] **Step 5: Commit.** `git commit -s -m "A FHIR Task names its workflow run, and a run is searched by group-identifier"`.

### Task 7: `GET /api/runs/{decision_id}`

**Files:**
- Modify: `src/mendari/server/audit_routes.py`, beside `audit_record`.
- Test: `tests/test_run_routes.py`, `tests/test_two_organizations.py`.

**Interfaces:**
- Consumes: `AuditStore.run` (Task 3).
- Produces:
  - **The route:** `GET /api/runs/{decision_id}`, tagged "Decisions", with the summary "Read a
    workflow run". The id of any decision in the run reads the whole run.
  - **What it answers:** what `run` returns, or
    `404 {"detail": f"unknown decision {decision_id}"}` when that is None.
  - **Who may read it:** like `GET /api/audit/{id}`, a scoped credential gets a `403`
    (ADR-0004), and reads the run through FHIR instead (Task 6).

- [ ] **Step 1: Write the failing tests.**

```python
def test_a_run_reads_whole_from_any_of_its_decisions(): ...
def test_an_unknown_decision_is_404(): ...
def test_a_run_holds_no_input_and_no_record(): ...
def test_a_scoped_credential_is_refused_and_told_where_to_read_a_run(): ...
# tests/test_two_organizations.py
def test_another_organizations_run_is_404_as_an_unknown_one_is(): ...
```

- [ ] **Steps 2 to 5:** see the tests fail, implement, see them pass, then
  `git commit -s -m "GET /api/runs/{id}: a workflow run's decisions, ids and states only"`.

### Task 8: The console's run page, and what a reviewer sees

**Files:**
- Create: `src/mendari/dashboard/run.js`.
- Modify:
  - `main.js`: `import "./run.js"`;
  - `skeleton.js`: a `run` entry;
  - `ui.js`: `export function runContext(item)`;
  - `review.js`: `reviewCard`, between the title row and `inputView`;
  - `audit.js`: the drawer, after the time and id line;
  - `style.css`: `.run-steps` and `.run-context`, tokens only.
- Test: `tests/browser/test_dashboard.py`, `tests/test_dashboard_contrast.py`.

**Interfaces:**
- Consumes: `GET /api/runs/{id}` (Task 7), and items' `record.run` and `followed_by` (Task 3).
- Produces:
  - **`views.run`**, at `#run/<id>`, with `views.run.agentless = true`.
    - **Its heading** is "Workflow run", or "Shadow workflow run".
    - **Each step,** in the run's order, shows:
      - `outcomeBadge`, its time, and a link `#audit/<id>` with the short id;
      - for a shadow run, whether it would have run automatically (M2);
      - its state:

        | The decision | The state shown |
        |---|---|
        | AUTO | "Automated" |
        | BLOCK | "Blocked" |
        | pending | "Waits for a person" |
        | resolved, label kept | "Confirmed by {reviewer}" |
        | resolved, label changed | "Overridden by {reviewer}" |
        | a reviewed abstention (`human_override` null) | "Resolved by {reviewer}" (L10) |
  - **`runContext(item)`** returns one of two lines, or `""`:
    - With `record.run`: "Part of a workflow run, after {links}: when this was decided, {states}."
      It shows the states as read when the decision was made, and links "See the run" for the
      current ones (L10).
    - With `followed_by`: "Starts a workflow run: {n} decisions follow it." and the link (M9).

- [ ] **Step 1: Write the failing browser tests** (`mendari-test/triage` on `live_server`).

```python
def test_a_run_page_lists_its_steps_in_order_with_their_states(page): ...
def test_a_shadow_run_page_says_which_steps_would_have_run_alone(page): ...
def test_a_review_card_names_the_earlier_decision_it_waited_on(page): ...
def test_the_first_decision_of_a_run_links_to_it(page): ...
```

- [ ] **Step 2: Run the tests.** Run `uv run pytest -m browser tests/browser/test_dashboard.py -k run -q`.

- [ ] **Step 3: Implement,** taking `monitoring.js`'s shape for the view.

- [ ] **Step 4: Run the tests again,** then `uv run pytest -m browser -q` and
  `uv run pytest tests/test_dashboard_contrast.py -q`.

- [ ] **Step 5: Commit.** `git commit -s -m "The console shows a workflow run, from every decision in it"`.

### Task 9: What a linked decision costs

**Files:**
- Modify: `tests/test_round_trips.py` (`SCENARIOS`, and `Scenario.work`, `requests_of` and
  `check_answer` for the new kind, M8), and `tests/baselines/round_trips.json`.

**Interfaces:**
- Consumes: the decide route with `after` (Task 5).
- Produces: four scenarios. Each first decides, unmeasured, the decision it follows.

  | Scenario | Measured decision | It follows | Compared with |
  |---|---|---|---|
  | `decide-after/open/off/AUTO` | `ex-01` | an AUTO `ex-01` | `decide/open/off/AUTO` |
  | `decide-after/open/off/HUMAN_REVIEW` | `ex-07` | an AUTO `ex-01` | `decide/open/off/HUMAN_REVIEW` |
  | `decide-after/signed-in/encrypt/HUMAN_REVIEW` | as above, signed in | an AUTO `ex-01` | `decide/signed-in/encrypt/HUMAN_REVIEW` |
  | `decide-after/open/off/CAPPED` | `ex-01` | a pending `ex-07` | nothing |

  `CAPPED` has figures of its own: what the cap adds, a text held where none was.

- [ ] **Step 1: Write the failing test.**

```python
COMPARED = {"decide-after/open/off/AUTO": "decide/open/off/AUTO",
            "decide-after/open/off/HUMAN_REVIEW": "decide/open/off/HUMAN_REVIEW",
            "decide-after/signed-in/encrypt/HUMAN_REVIEW": "decide/signed-in/encrypt/HUMAN_REVIEW"}

def test_a_linked_decision_costs_one_read_session_more_and_nothing_under_the_lock():
    held = baseline()["scenarios"]
    for linked, plain in COMPARED.items():
        assert held[linked]["sessions"] == held[plain]["sessions"] + 1
        assert held[linked]["round_trips"] == held[plain]["round_trips"] + 5
        assert held[linked]["exclusive_sessions"] == held[plain]["exclusive_sessions"]
        assert held[linked]["statements_under_lock"] == held[plain]["statements_under_lock"]
```

- [ ] **Step 2: Write the baselines.** Run
  `MENDARI_ROUND_TRIPS=update uv run pytest tests/test_round_trips.py -n0` on Mendari's own
  Postgres. `git diff tests/baselines/round_trips.json` must show only the four new lines.

- [ ] **Step 3: Run the measures.**
  - `uv run pytest tests/test_round_trips.py`, direct and pooled (`MENDARI_TEST_POOLER_URL`).
  - `MENDARI_LOCK_RATCHET=check uv run pytest -n 6`.
  - `uv run python scripts/bench_chain.py --check tests/baselines/bench_chain.json`.

- [ ] **Step 4: Commit.** `git commit -s -m "A linked decision costs one read session more, and nothing under the lock"`.

### Task 10: The decision record and the documents

**Files:**
- Create: `docs/decisions/ADR-0030-a-workflow-run-links-decisions.md` (check the number is free on
  main) and `src/mendari/dashboard/snippets/runs.sh`.
- Modify:
  - `mkdocs.yml`'s nav: the ADR (L4).
  - `src/mendari/server/snippets.py`: `FILES`.
  - `docs/guides/api.md`: a section `## Workflow runs` after `## Quickstart in three calls`.
  - `docs/spec/agent-manifest.md`:
    - §12, a sentence on `run` and `shadow.held_from`;
    - §14.5, three steps after the others, not two (L4).
  - `CLAUDE.md`: the rule "**A workflow run only lowers automation** (ADR-0030)".
  - `CHANGELOG.md`: "Unreleased". It names `$decide`'s shadow mode, the refusals, and the items'
    new keys.

- [ ] **Step 1: Write the ADR.**
  - **Status:** Accepted, at the merge.
  - **Context:** spec §1, and the two poor shapes.
  - **Decision:**
    - the link, the run and its order;
    - the refusals, every route that decides, the record, the four columns and the partial index;
    - shadow runs and `held_from`;
    - the run cap (step 7's behaviour, stated on its own terms);
    - `GET /api/runs/{id}`, `groupIdentifier` and its search;
    - the limits.
  - **Consequences:**
    - mark 3, and an older release refused;
    - `MAX_RUN` is held when a decision is linked, so N steps in flight can take a run to 199 + N;
    - a shadow decision made before 0.3.0 reads as live (L6);
    - a pilot's hold is not shadow mode (W3);
    - a scoped credential reads runs through FHIR.
  - **Alternatives:**
    - the design's B and C;
    - a caller's id as a run's id;
    - "case" as the word;
    - `created_at` as the order.

- [ ] **Step 2: Write the guide section.** It shows `runs.sh`: decide, decide again with `after`,
  read the run.
  - **How a caller waits:** read the earlier decision (or its Task) until it settles, then decide
    the next step.
  - **A step decided too early** waits for its own review. Decide it again after the earlier one
    settles, and the early one stays in the queue for a person (L4).
  - **Which credential reads what.**

- [ ] **Step 3: Check and commit.**
  - `uv run python scripts/check_doc_snippets.py`, and the documentation tests
    (`uv run pytest tests -k "doc or adr or vocabulary or snippet" -q`).
  - `git commit -s -m "ADR-0030 and the guide: a workflow run links decisions"`.

### Task 11: Ready to release (0.3.0)

Once the two independent reviews are clean, on the same branch, and once 0.2.2 is on PyPI.

**Files:**
- **The version:** `pyproject.toml`, `src/mendari/__init__.py`, `uv.lock`, docker-compose's five
  images, the README's status line, the CI guide's six action pins and its
  `mendari-hq/mendari@v0.3.0` (`tests/test_ci_scaffold.py`), and the site install guide's image
  tag.
- **The changelog:** `CHANGELOG.md` ("Unreleased" becomes "0.3.0").
- **The terminology pins:** `tests/test_terminology.py`. Its `UNRELEASED` entries move to the new
  version.
- **The older releases:**
  - `tests/support/older.py`: `RELEASES` gains 0.2.2 (`mark="mendari-engine/2"`), with its
    wheel's name, address, sha256 and upload time from
    `https://pypi.org/pypi/mendari/0.2.2/json`.
  - Every text that names the older releases.

**Steps:**

- [ ] **Step 1: The bump.** Make the changes above, then `uv run pytest -n 6` on SQLite and on
  Postgres.
- [ ] **Step 2: The older releases.** `uv run pytest -m older` on both backends.
  - 0.1.2, 0.2.0, 0.2.1 and 0.2.2 are each refused at `/3`.
  - `AT_THIS_MARK` is empty until a release writes `/3`, and the release notes say so.
- [ ] **Step 3: The pin.** `MENDARI_WRITE_PIN=1 uv run pytest -n 6`, then `git diff tests/pins/`
  must be empty.
- [ ] **Step 4: The rest:**
  - `uv run pytest -m browser`;
  - `MENDARI_SITE_E2E=1 uv run pytest tests/test_site_e2e.py -n0 -p no:cacheprovider`;
  - `uv run python scripts/check_doc_snippets.py`;
  - ruff, its format check, mypy, and `lint-imports`.
- [ ] **Step 5: Commit and push.** `git commit -s -m "0.3.0: workflow runs"`, push, and see every
  check green. The merge and the release wait for the owner's go.
