# W1: Workflow runs Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** A decide call can name the decisions it follows (`after=<decision id>`). Mendari links
them into a workflow run, keeps the run in the audit chain, caps automation while anything earlier
in the run is unsettled, and shows the run through the API, FHIR and the console.

**Architecture:**
- The rules are pure functions in a new gate module, `core/workflow_runs.py`.
- The cap is step 9 of `apply_policy`, built with step 7's own `lowered`.
- The store reads a workflow run in one read session, from four new columns of `decisions`.
- Those columns sit behind the engine's mark `mendari-engine/3` (ADR-0028).

**Tech Stack:** Python 3.11 to 3.13, uv, pydantic v2, FastAPI, SQLite and Postgres, the ES-module
dashboard (no build step), pytest with Playwright for the browser suite, and mutmut through
`scripts/run_mutmut.py`.

**Spec:** `notes/workflows.md` (approved 2026-12-03). Read it whole: §1, §2, the W1 part of §5,
§6, "Waves, and their order", and "Refined in W1's plan".

**Reviews:** five independent design reviews of this plan. Their reports are in the lead's working
notes, outside the repository: `handoff/w1-plan-review/`, `handoff/w1-plan-recheck/`,
`handoff/w1-plan-recheck2/`, `handoff/w1-plan-recheck3/` and `handoff/w1-plan-recheck4/`.

| Review | Found | Ids |
|---|---|---|
| First | 29 points: 2 High, 10 Medium, 11 Low, 6 Nit | H1, M4, L7, ... |
| Second | 19 points: 3 Medium, 11 Low, 5 Nit | RM1, RL7, RN2, ... |
| Third | 13 points: 1 Medium, 4 Low, 8 Nit | TM1, TL2, TN5, ... |
| Fourth | 7 points: 4 Low, 3 Nit | FL1, FN2, ... |
| Fifth | 5 points: 1 Low, 4 Nit | VL1, VN1, ... |

Every point is taken. A step that answers one cites its id.

## Global Constraints

- **When it starts.** Once 0.2.2 (#395) and the test measures (#397) are both merged into main,
  on a branch `eng/w1-workflow-runs` from main. Task 11 also needs 0.2.2 on PyPI. Every file and
  line named here was read on those two branches before they merged: read each again on main
  before changing it.
- **Spec version.** It stays `"0.4"`. W1 changes no manifest.
- **Policy only lowers automation.** The workflow run cap turns AUTO into HUMAN_REVIEW and nothing
  else. Nothing lifts it, governance included, and no manifest switches it off.
- **What a live decision without `after` changes** (RL8). Nothing else of it changes:
  - Its row carries its agent's digest.
  - Its FHIR Task names its workflow run (`groupIdentifier`).
  - Its items gain `workflow_run_id`, `after_ids`, `agent_digest` and `held_from`.
  - The decision that started a workflow run others joined also gains `followed_by` where it is
    shown (TN2).
  - Everything else is 0.2.2's: its record's keys and hash, its statements, its round trips, and
    its service request. `$decide` reads its record back without counting followers (RL2, TN1).
  - A shadow decision's record and answer also gain `shadow: {held_from}`.
- **Nothing is dropped silently.**
  - Every route that decides either takes `after` and shadow mode, or refuses them with a `422`.
  - An empty or malformed `after` is refused, never read as no link.
  - Shadow mode is read from every value sent, by query and by header. Any yes wins, and a value
    that is neither a yes nor a no is refused (RL7, TM1, TL1).
- **Links stay inside an organization.** A link is held to the organization its decision will be
  recorded for, never only to what the caller may read (RM2).
- **Limits:**
  - `MAX_AFTER = 16`: the ids one call may name.
  - `MAX_RUN = 200`: the decisions a workflow run may hold, checked when a decision is linked.
  - `MAX_SAID = 3`: the earlier decisions of each kind a reason names, before "and N more".
  - `MAX_READ = 2 * MAX_RUN`: the rows a read of a run returns. Past it, the read returns the
    earliest rows and says `truncated` (RL3, TN5).
- **Words** (L2, RN2, TN3).
  - It is a "workflow run" everywhere: in reasons, names, keys, routes, CSS classes and the
    console. Unqualified "run" already means ADR-0024's repeated runs, the scheduled jobs' runs
    and the console's evaluation runs.
  - It is never a "case": a case is one input to decide.
  - A short id is the first 8 characters of a decision id.
- **The order of a workflow run** (M1). No decision ever comes before one it follows. The rest are
  ordered by `(created_at, id)`. `created_at` is each instance's own clock, at millisecond
  resolution, so it is never the only order.
- **No PHI, ever.** Run views, reasons and reports carry ids and states only.
- **Credentials (ADR-0004).** A scoped credential reads no audit. It reads a workflow run through
  FHIR, with `Task?group-identifier=` under the scope `system/Task.s`.
- **ADR-0028.**
  - The table change raises the engine's mark to `mendari-engine/3`, with its migration, its pin
    (`tests/pins/mendari-engine-3.json`) and the older-releases tests.
  - The registry's mark stays `/2`.
- **The E0 measures hold** (M6, RM3, TN4).
  - Branch coverage floors only rise.
  - The gate code is `core/policy.py`, `core/spec.py` and now `core/workflow_runs.py`. It is listed
    in three places, which a test holds equal:
    - the mutation measure's `only_mutate`;
    - the mutation measure's `GATE`;
    - the coverage measure's `changed.complete`.
  - Every line and branch of the gate code runs. Its mutation score stays 100%, as
    `scripts/run_mutmut.py` makes the mutants, and any equivalent is recorded with its reason.
  - The gate code keeps the measures' shape (FN1, VN1):
    - **At module level,** only a docstring, imports, assignments of one name, functions and
      classes. So no unpacking such as `A, B = ...`, and no `if`, `try` or `with` there.
    - **In a class's body,** only a docstring, assignments of one name, fields and methods. So no
      class inside a class.
    - **Inside a function's body,** no `def`, `class` or lambda default.
    - **No lambda anywhere but inside a function's body.** That rules one out in a value at
      module or class level, a field's default, a parameter's default, a decorator, and a class's
      bases.
    - **Module-level values** are plain data of exactly their kind.
    - **The module** imports `annotations` from `__future__`.
  - **In `core/workflow_runs.py`,** no decorated function but a bare `@classmethod`, so that
    mutmut mutates every function. The measures record any other as `unmutated`, as
    `core/spec.py`'s validators are. A decorated class, such as `@dataclass(frozen=True)`, is
    allowed.
- **Commits.** `git commit -s`, small, pushed as you go. Never rebase or force-push.
- **After the last task.**
  - Two independent reviews, and every finding fixed and re-checked until clean.
  - CI green on every check.
  - Merging deploys W1 and migrates the hosted database to `/3` (`MENDARI_MIGRATE=on`). So the merge
    waits for the owner's go, and so does the release.

## Review Focus

These six conditions are the most likely to bite a caller. Each has its test in the task that owns
it.

1. **Another organization's decision named in `after`.** It must be refused exactly as an unknown
   id is: the same status, the same body but for the id, nothing recorded, and no quota of the
   organization spent. The guard's per-caller rate and daily count is another matter: it counts
   every request (TN7).
   - This holds on a signed-in route.
   - It also holds where no organization is set, in open mode and in `mendari mcp` (RM2).

   (Tasks 3 and 5)
2. **`after` or shadow mode sent where it isn't taken.** The same goes for either sent empty or
   malformed, a shadow value that is neither yes nor no, and a shadow yes sent beside a no. Each
   must be answered before anything is decided. Otherwise the caller believes in a cap or a hold it
   doesn't have (H2, RL6, RL7, TM1). (Tasks 1 and 5)
3. **A review that lands while the next step is deciding.** The decision keeps what it read, and
   the cap errs toward a person. (Task 4)
4. **`verify` on an intact chain never reports a break** (H1, RL9). (Task 3) This covers:
   - steps in the same millisecond;
   - two instances whose clocks differ;
   - a checkpoint between two steps;
   - a store not yet migrated;
   - a decision made before 0.3.0.
5. **A deploy between two steps.** The later step goes to a person, naming the earlier one.
   (Task 4)
6. **A workflow run at its limits** (M4, RL3). (Tasks 1, 3 and 4) This covers:
   - 200 decisions;
   - a ladder of links, which a naive walk would follow exponentially;
   - reasons bounded to `MAX_SAID` of each kind;
   - a full run, which answers `422`, never `404`;
   - a read past `MAX_READ` rows, which says `truncated`.

---

### Task 1: The workflow run's rules (`core/workflow_runs.py`)

**Files:**
- Create: `src/mendari/core/workflow_runs.py` and `tests/test_workflow_runs.py`.
- Modify:
  - `src/mendari/errors.py`: two classes.
  - `src/mendari/server/errors.py`: `_STATUS`.
  - `pyproject.toml`: `[tool.mutmut]`'s `only_mutate`, its test selection, and the comment above it
    that says "the two modules" (TL4).
  - `tests/baselines/coverage.json`: `changed.complete` (RM3).
  - `tests/test_mutation_score.py`: `GATE`, the test that holds the three lists equal (RM3), and
    `test_the_job_s_minutes_are_given_where_its_runs_are_named`, which finds `CLAUDE.md`'s line by
    its opening (TL4).
  - `tests/test_coverage_floors.py:1178`. It pins the two-file list; it becomes `list(GATE)` (TL4).
  - `tests/test_gate_constants.py`: `MODULES`, the tables it pins, and its docstring.
  - `tests/conftest.py`: the files `-m core` runs.
- Update every text that says the gate code is two modules (M6, RM3, TL4):
  - `CLAUDE.md`: the rules, and the commands block's line on the gate code's mutation score.
  - `ci.yml`: its comment.
  - `scripts/check_mutants.py`: its docstring and its summary line.
  - `scripts/check_coverage.py`: its docstring, on `changed.complete`.
  - `tests/baselines/mutation.json`: its `about`.
  - `tests/baselines/README.md`.
  - `docs/engineering-standard.md`: row 12, twice.

**Interfaces:**
- Consumes: `Outcome` (`mendari.core.spec`); `MendariError` and `AgentNotFoundError`
  (`mendari.errors`).
- Produces:
  - **Constants:**
    - `MAX_AFTER = 16`, `MAX_RUN = 200`, `MAX_SAID = 3`, `MAX_READ = 400`.
    - The states `SETTLED = "settled"`, `WAITS = "waits"`, `BLOCKED = "blocked"`.
    - The versions `SAME = "same"`, `OTHER = "other"`.
    - `DECISION_ID`, the compiled pattern of a lowercase UUID 4.
  - **Reasons** (RN1, FN2). `{id}` is a short id. Each reason is chained with its decision, so
    every one is written out whole:
    - **Waits:**
      - one named: `an earlier decision in its workflow run ({id}) waits for a person`
      - one more: `and 1 more earlier decision in its workflow run waits for a person`
      - n more: `and {n} more earlier decisions in its workflow run wait for a person`
    - **Blocked:**
      - one named: `an earlier decision in its workflow run ({id}) was blocked`
      - one more: `and 1 more earlier decision in its workflow run was blocked`
      - n more: `and {n} more earlier decisions in its workflow run were blocked`
    - **Another version:**
      - one named: `an earlier decision in its workflow run ({id}) was made by another version of the agent`
      - one more: `and 1 more earlier decision in its workflow run was made by another version of the agent`
      - n more: `and {n} more earlier decisions in its workflow run were made by another version of the agent`
  - **`@dataclass(frozen=True) class RunRow`:**
    - `id: str`, `created_at: str`, `outcome: Outcome`, `review_status: str`, `digest: str`;
    - `after: tuple[str, ...]`;
    - `held_from: Outcome | None`: the outcome a shadow decision was held from. It is None for a
      live decision, and for any decision recorded before 0.3.0.
  - **`@dataclass(frozen=True) class Upstream`:** `id`, `state`, `version`, and `to_dict()`.
  - **`@dataclass(frozen=True) class RunLink`:**
    - `id: str`: the workflow run's id, which is its first decision's id.
    - `after: tuple[str, ...]` and `upstream: tuple[Upstream, ...]`.
    - `to_dict()` gives `{"id", "after", "upstream": [...]}`.
    - There is no `from_dict` until something reads one back, which is E6's replay (TN8).
  - **Functions:**
    - `named(after: Sequence[str]) -> tuple[str, ...]`
    - `ordered(rows: Sequence[RunRow]) -> list[RunRow]`
    - `state_of(row: RunRow, *, shadow: bool) -> str`
    - `link(after: tuple[str, ...], run: str, rows: Sequence[RunRow], *, digest: str, shadow: bool) -> RunLink`
    - `caps(found: RunLink) -> tuple[str, ...]`. It is read as `workflow_runs.caps`, never beside
      the repeated runs' caps unqualified (TN3).
  - **Errors:**
    - `class WorkflowRunConflict(MendariError)`, answered `409`.
    - `class WorkflowRunRefused(MendariError)`, answered `422`.

- [ ] **Step 1: Write the failing tests** in `tests/test_workflow_runs.py`.

```python
A, B, C = (str(uuid.uuid4()) for _ in range(3))

def test_named_keeps_the_first_of_each_id_in_order():
    assert workflow_runs.named([f" {A} ", B, A]) == (A, B)

@pytest.mark.parametrize("bad", ["", " ", "x", A.upper(), A + "0", "../etc"])
def test_named_refuses_an_empty_or_malformed_id_and_never_echoes_it(bad): ...   # H2, L5
def test_named_refuses_more_than_16_ids(): ...
def test_ordered_never_puts_a_decision_before_one_it_follows(): ...              # M1: equal stamps; a later step stamped earlier
def test_ordered_keeps_every_row_of_a_cycle_and_ends(): ...                      # RN4
def test_link_walks_a_ladder_of_200_in_linear_visits(): ...                      # M4
def test_link_refuses_a_full_run_before_looking_up_any_id(): ...                 # M4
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
    (HUMAN_REVIEW, "pending", HUMAN_REVIEW, True, "waits"),
    (ABSTAIN, "pending", ABSTAIN, True, "waits"),              # TL3
    (HUMAN_REVIEW, "resolved", HUMAN_REVIEW, True, "settled"), # TL3: a reviewed shadow step
    (BLOCK, "not_required", BLOCK, True, "blocked"),           # TL3: a blocked shadow step
    (HUMAN_REVIEW, "pending", AUTO, False, "waits"),           # L9: never settled for a live call
    (AUTO, "pending", None, False, "waits"),                   # RN4, FL1: a review status AUTO never has
    (AUTO, "resolved", None, False, "waits"),                  # FL1
    (HUMAN_REVIEW, "not_required", None, False, "waits"),      # VL1: a review status it never has
    (ABSTAIN, "not_required", None, False, "waits"),           # VL1
    (BLOCK, "pending", None, False, "blocked"),                # VL1: a BLOCK caps whatever its review
    (BLOCK, "resolved", None, False, "blocked"),               # VL1
])
def test_the_state_the_workflow_run_cap_reads(outcome, review, held_from, in_shadow, state): ...

def test_caps_name_three_of_each_kind_then_how_many_more(): ...                  # M4, RN1: one more, and n more
def test_caps_are_empty_when_every_earlier_decision_is_settled_and_the_same_version(): ...
# tests/test_mutation_score.py
def test_the_gate_code_is_one_list_for_both_measures(): ...                      # RM3: only_mutate == GATE == changed.complete
```

- [ ] **Step 2: Run the tests.** Run `uv run pytest tests/test_workflow_runs.py -q`. Expected: the
  import of `mendari.core.workflow_runs` fails.

- [ ] **Step 3: Implement.**
  - **`named`** strips each value and keeps the first of each. It raises `WorkflowRunRefused` in
    three cases, and neither of the first two repeats the value:
    - `"after names an empty decision id"`;
    - `"after names something that is not a decision id"`;
    - `f"after names {n} decisions, more than {MAX_AFTER}"`.
  - **`ordered`** sorts topologically over each row's `after`. Among the rows that are ready, it
    takes the least `(created_at, id)`. An id outside `rows` is ignored. Rows left when none is
    ready (a cycle, which only an altered store has) follow in `(created_at, id)` order.
  - **`state_of`** decides by the outcome and the review status (TL3, FL1). It reads `held_from`
    in one case only. Taking the rules in order:
    1. AUTO whose review is `not_required` is settled.
    2. BLOCK is blocked, whatever its review.
    3. HUMAN_REVIEW or ABSTAIN whose review is `resolved` is settled.
    4. In a shadow call (`shadow=True`), a HUMAN_REVIEW that is `pending` and `held_from` AUTO is
       settled: shadow mode alone held it.
    5. Everything else waits. That includes an AUTO, a HUMAN_REVIEW or an ABSTAIN with a review
       status Mendari never gives it, which only an altered store holds (VL1). Such a row keeps
       the next step with a person. A BLOCK's is rule 2's.
  - **`link`** works in this order:
    1. **The limit first.** At `len(rows) >= MAX_RUN`, it raises
       `WorkflowRunRefused(f"workflow run {run[:8]} holds {MAX_RUN} decisions, the most one holds")`.
    2. **Missing ids.** A named id not in `rows` raises
       `AgentNotFoundError(f"unknown decision {id}")`.
    3. **Mixed shadow-ness.** A named row whose shadow-ness (`held_from is not None`) differs from
       the call's raises
       `WorkflowRunConflict("a live decision cannot follow a shadow decision, nor a shadow decision a live one")`.
    4. **The walk.** It goes back through `after`, keeping a set of what it has seen.
  - **`caps`** goes by kind: waits, then blocked, then another version. For each kind it names the
    first `MAX_SAID` decisions in order, then gives the "more" reason.
  - **Elsewhere,** do everything the file list names. Add `tests/test_workflow_runs.py` to `-m core`
    and to mutmut's test selection.

- [ ] **Step 4: Run the tests again, then the measures.**
  - Run
    `uv run pytest tests/test_workflow_runs.py tests/test_gate_constants.py tests/test_mutation_score.py tests/test_coverage_floors.py -q`.
  - Then `rm -rf mutants && PYTHONHASHSEED=0 uv run python scripts/run_mutmut.py`, as CI's job runs
    it.
  - Then `uv run python scripts/check_mutants.py --budget 600 --base origin/main`, which exits 0 at
    100.00%.

- [ ] **Step 5: Commit.** `git commit -s -m "A workflow run's rules: its order, what an earlier decision's state is, and what its cap says"`.

### Task 2: Step 9, the workflow run cap (`core/policy.py`)

**Files:**
- Modify:
  - `src/mendari/core/policy.py`;
  - the pinned defaults in `tests/test_gate_constants.py`;
  - the rule in `CLAUDE.md` that counts the policy's steps.
- Test: `tests/test_policy.py`, `tests/test_caps_together.py`.

**Interfaces:**
- Consumes: `lowered`, unchanged, and `workflow_runs.caps`'s output (Task 1).
- Produces:
  - `apply_policy(..., actions: Sequence[str] = (), workflow_run: Sequence[str] = ()) -> PolicyResult`.
  - `PolicyInputs.workflow_run: Sequence[str] = ()`, which `apply` passes on.

- [ ] **Step 1: Write the failing tests.**

```python
WAITS = "an earlier decision in its workflow run (aaaaaaaa) waits for a person"

def test_the_workflow_run_cap_turns_auto_into_human_review_saying_a_person_decides():
    result = apply_policy(manifest, confident, {}, workflow_run=(WAITS,))
    assert result.outcome is Outcome.HUMAN_REVIEW
    assert result.reasons[-1] == f"{WAITS}; a person decides"
def test_the_workflow_run_cap_keeps_an_outcome_already_going_to_a_person_and_adds_its_reason(): ...
def test_the_workflow_run_cap_leaves_a_block_standing_with_its_reason_as_a_note(): ...
def test_the_workflow_run_cap_comes_after_the_actions_cap(): ...
def test_no_governance_approval_lifts_the_workflow_run_cap(): ...
def test_policy_inputs_carry_the_workflow_run_cap_to_a_replay(): ...
```

  In `tests/test_caps_together.py`:
  - every cap together puts this cap's reason last;
  - the property tests also draw `workflow_run` (L9).

- [ ] **Step 2: Run the tests.** Expected: unexpected keyword argument `workflow_run`.

- [ ] **Step 3: Implement.**
  - `apply_policy` returns `lowered(_action_capped(lowered(decided, caps), actions), workflow_run)`.
  - Every text that counts the steps learns the ninth (RN5):
    - **The module docstring.** Step 8 is no longer "last". It reads "Steps 3 to 9" and "all
      nine", and it adds step 9: the workflow run cap (ADR-0030) comes last, lowers as step 7's
      caps do, and nothing lifts it.
    - **The line at `:47`,** "A reason of steps 7 and 8 ends", and the comments at `:241` and
      `:285`.
    - **`lowered`'s docstring,** which now serves steps 7 and 9.
    - **The rule in `CLAUDE.md`.**

- [ ] **Step 4: Run the tests again, then the measures as in Task 1, Step 4.**

- [ ] **Step 5: Commit.** `git commit -s -m "Step 9: a decision is never more automated than the workflow run before it"`.

### Task 3: Mark 3, with the workflow run in the record, the columns and `verify`

**Files:**
- Create:
  - `src/mendari/core/audit/_workflow_runs.py`, holding `_WorkflowRuns`;
  - `tests/test_workflow_run_store.py` and `tests/test_workflow_run_verify.py`;
  - `tests/pins/mendari-engine-3.json`, written in Step 6.
- Modify:
  - `src/mendari/core/decision.py`: `DecisionResult` and `to_dict`.
  - `src/mendari/core/audit/_schema.py`: `ENGINE_SCHEMA`, `_TABLES`, `_migrate`, and the comment
    at `:250`.
  - `src/mendari/core/audit/_decisions.py`: the INSERT, `_row`, `get`'s `followers`, and
    `_followed_by`.
  - `src/mendari/core/audit/_review.py`: `pending_reviews`' `followers`. The route that passes it
    is Task 7's.
  - `src/mendari/core/audit/_verify.py`.
  - `src/mendari/core/audit/__init__.py`.
  - `src/mendari/core/db.py`: the comment at `:16`, and `migration_waited`, which names the table
    it waited for (M5).
  - `pyproject.toml`: the import layers. `_workflow_runs` goes in the top layer.
  - `tests/support/released.py`: `downgrade` gains `to`.
  - `tests/support/writer_pin.py`: the declared vocabularies.
  - `tests/test_writer_pin.py`: every released pin is held.
  - `tests/conftest.py`: `-m core`.
  - The tests that name the mark: `tests/test_migrate.py`, `tests/test_schema_baseline.py`,
    `tests/test_writer_fence.py` (its "newer release" becomes `/4`), `tests/test_deploy.py` and
    `tests/test_site_e2e.py`.
  - The texts: `CLAUDE.md`'s line on the mark, `docs/operations/upgrades.md` and
    `docs/operations/incident-runbook.md`.

**Interfaces:**
- Consumes: from Task 1, `RunRow`, `RunLink`, `link`, `ordered`, `MAX_RUN`, `MAX_READ` and
  `WorkflowRunConflict`.
- Produces:
  - **`DecisionResult`** gains two fields:
    - `workflow_run: RunLink | None = None`;
    - `held_from: Outcome | None = None`.

    `to_dict`, and so `to_record`, gains `"workflow_run": workflow_run.to_dict()` and
    `"shadow": {"held_from": held_from.value}`, each only when set.
  - **Four columns of `decisions`,** and one index:
    - `workflow_run_id`;
    - `after_ids`: a JSON list;
    - `agent_digest`: written for every new decision;
    - `held_from`;
    - the index
      `CREATE INDEX IF NOT EXISTS decisions_workflow_run ON decisions (workflow_run_id) WHERE workflow_run_id IS NOT NULL`.
  - **`AuditStore.workflow_run_rows(after: tuple[str, ...], *, agent_id: str) -> tuple[str, list[RunRow]]`.**
  - **`AuditStore.workflow_run(decision_id: str) -> dict[str, Any] | None`.** Given any decision
    of a workflow run, it returns the whole run (M3), or None when the decision is not in this
    organization. Its answer:
    - `{"id": <the run's id>, "agent_id", "shadow": bool, "truncated": bool, "decisions": [...]}`;
    - the decisions are in `ordered` order;
    - each decision has exactly `id`, `created_at`, `agent_version`, `outcome`, `recommendation`,
      `priority`, `review_status`, `final_label`, `human_override`, `reviewer`, `resolved_at`,
      `after` (a list) and `held_from`.
  - **`followed_by`** (M9, RL2, TN2):
    - **What it is:** a count of the decisions that joined a workflow run.
    - **Which decision carries it:** only the run's first decision. Every other item lacks the key.
    - **Where it is counted, only where it is shown:**
      - `get(decision_id, *, reader=None, followers=False)` counts it with `followers=True`;
        `GET /api/audit/{id}` passes `followers=True`;
      - `pending_reviews(..., followers=False)` counts it for a page with `followers=True`; the
        `/api/review` route passes it, and the MCP tool `review_queue` does not;
      - `item()` and `$decide`'s read-back never count it.
    - **On an older store:** it is read only where the store's catalog has the column.

- [ ] **Step 1: Write the failing tests.** Each runs on SQLite and on Postgres (`db_target`).

```python
# tests/test_workflow_run_store.py
def test_a_live_decision_without_after_records_as_before(): ...               # record keys and hash == 0.2.2's; agent_digest set
def test_a_shadow_decision_without_after_records_only_what_it_was_held_from(): ...   # RL8
def test_a_linked_decision_keeps_its_workflow_run_in_its_record_and_columns(): ...
def test_workflow_run_rows_reads_from_columns_in_one_read_session(): ...      # two statements; a third only for rows made before 0.3.0
def test_workflow_run_rows_answers_unknown_another_organizations_and_another_agents_alike(): ...
def test_with_no_organization_set_another_organizations_decision_is_unknown(): ...   # RM2
def test_workflow_run_rows_refuses_ids_of_two_workflow_runs(): ...
def test_a_workflow_run_reads_whole_from_any_of_its_decisions(): ...
def test_a_workflow_run_reads_in_order_with_ids_and_states_only(): ...
def test_a_workflow_run_past_its_read_returns_its_earliest_rows_and_says_truncated(): ...   # RL3, TN5
def test_a_store_not_yet_migrated_reads_a_decision_as_a_workflow_run_of_one(): ...
def test_followed_by_is_counted_on_a_first_decision_where_shown_and_nowhere_else(): ...    # TN2: get(followers=True), the queue with followers; not item(), not the MCP queue
def test_a_store_taken_back_to_mark_2_answers_the_record_the_task_and_the_queue_as_before(): ...   # RL2
def test_a_decision_recorded_at_mark_2_joins_a_workflow_run_once_migrated(): ...   # L6, RN3
# tests/test_workflow_run_verify.py
def test_verify_holds_the_columns_to_the_record(): ...                        # RL9; a break's reason is "decision" (TN6)
def test_verify_breaks_on_after_naming_another_workflow_run_agent_or_organization(): ...
def test_verify_passes_linked_decisions_with_one_created_at(): ...            # H1
def test_verify_passes_a_later_decision_stamped_earlier(): ...                # H1
def test_verify_from_a_checkpoint_between_two_steps_passes(): ...             # H1
def test_verify_of_a_store_not_yet_migrated_passes(): ...                     # H1
def test_verify_passes_a_decision_made_before_0_3_0(): ...                    # RL9
# tests/test_migrate.py
def test_a_store_taken_back_to_mark_2_has_the_catalog_the_mark_2_pin_holds(): ...
def test_a_store_at_mark_2_migrates_to_3_and_matches_a_new_store(): ...
def test_migrate_check_says_2_would_be_migrated_to_3(): ...
```

- [ ] **Step 2: Run the tests.** Expected: the columns and the methods are missing.

- [ ] **Step 3: The schema and the migration.**
  - `ENGINE_SCHEMA` gets `version=3`.
  - The four columns go last in the table, and the index goes in the DDL.
  - `_migrate` gets the step "2 to 3: a decision's workflow run (ADR-0030)": four
    `ALTER TABLE decisions ADD COLUMN ... TEXT`.
  - `_Decisions.record` writes `agent_digest` for every decision, `held_from` for a shadow one,
    and `workflow_run_id` and `after_ids` for a linked one.
  - `_row` parses `after_ids` into a list.

- [ ] **Step 4: The reads and `verify`.**
  - **`workflow_run_rows`** runs in one `snapshot`, under `_scope()`:
    1. **The named rows** (`id`, `workflow_run_id`, `agent_id`, `org`).
       - A missing row, a row of another agent, or a row of an organization other than the one
         this decision will be recorded for (`tenancy.current() or tenancy.DEFAULT_ORG`) raises
         `AgentNotFoundError(f"unknown decision {id}")` (RM2).
       - Ids of two workflow runs raise
         `WorkflowRunConflict("after names decisions of two workflow runs; a decision joins one")`.
    2. **The run's rows,** from the columns:
       `WHERE (id = ? OR workflow_run_id = ?) LIMIT MAX_RUN + 1`.
    3. **Rows made before 0.3.0,** whose `agent_digest` is NULL. Their records are read for the
       digest.
  - **`workflow_run`** resolves the decision's workflow run, then reads
    `ORDER BY created_at, id LIMIT MAX_READ + 1` (TN5).
    - Past `MAX_READ` it returns the earliest `MAX_READ` rows, in `ordered` order, and says
      `truncated: true`.
    - On a store whose mark is below 3, the decision is a workflow run of one.
    - It reads under the items' scope.
  - **`verify`** (H1, RL9, TN6) checks the rules below, only where the catalog has the columns.
    A break of any of them has the reason `"decision"`, as `_row_as_chained`'s does.
    - **`agent_digest`** is the record's digest, or NULL for a decision made before 0.3.0.
    - **`workflow_run_id` and `after_ids`** are NULL exactly where the record has no
      `workflow_run`.
    - **`held_from`** is NULL exactly where the record has no `shadow`.
    - **Each `after` id** names a decision of the same organization, agent and workflow run.
    - **In a full verification only,** that decision's `decision.created` comes earlier in the
      chain (`seq`). Never judge order by `created_at`.
    - **From a checkpoint,** the decisions a page's records name are read in the page's batches.

- [ ] **Step 5: The harness and the texts** (M7, RN3).
  - **`released.py`:** `downgrade(target, kind, to=1)`. Taking a store back from 3 to 2 drops the
    index before the columns, then fences and marks it at 2.
  - **`writer_pin.py`** declares three vocabularies:
    - `workflow_run.upstream[].state`: `settled`, `waits`, `blocked`;
    - `workflow_run.upstream[].version`: `same`, `other`;
    - `shadow.held_from`: the four outcomes.
  - **`test_writer_pin.py`** compares every pin a tag holds with that tag's.
  - **`upgrades.md`** says what the migration holds (`ACCESS EXCLUSIVE` on `decisions` and the
    chain's lock) and for how long per million decisions, measured on Postgres.

- [ ] **Step 6: Run everything, the pin first.**
  1. `MENDARI_WRITE_PIN=1 uv run pytest -n 6`, a whole run that passes, writes the pin.
  2. Then `uv run pytest -n 6` on SQLite, then with `MENDARI_TEST_DATABASE_URL`.
  3. Then `uv run pytest -m older` on both: 0.2.1 is now an older release, refused at `/3`.
  4. Then `uv run lint-imports` and `uv run mypy src tests`.

- [ ] **Step 7: Commit.** `git commit -s -m "Mark 3: a decision's workflow run, in its record, four columns and verify"`.

### Task 4: The engine links a decision (`Decision.decide`)

**Files:**
- Modify: `src/mendari/core/decision.py` (`decide`, `decide_fhir`).
- Test: `tests/test_workflow_run_decisions.py`. It is new, runs in `-m core`, and decides with
  `mendari-test/triage` on a store.

**Interfaces:**
- Consumes: Tasks 1 to 3.
- Produces:
  - `Decision.decide(inputs, *, ..., shadow: bool = False, after: Sequence[str] = ()) -> DecisionResult`
  - `Decision.decide_fhir(..., shadow: bool = False, after: Sequence[str] = ())`

- [ ] **Step 1: Write the failing tests.**

```python
def test_a_decision_after_an_automated_one_can_automate(): ...
def test_a_decision_after_one_that_waits_goes_to_a_person_naming_it():
    assert later.reasons[-1] == f"an earlier decision in its workflow run ({first.id[:8]}) waits for a person; a person decides"
def test_once_the_earlier_decision_is_reviewed_the_next_can_automate(): ...
def test_a_decision_after_a_block_goes_to_a_person(): ...
def test_a_decision_after_another_digest_goes_to_a_person_naming_it(): ...            # Review Focus 5
def test_a_decision_joins_the_workflow_run_of_its_first_decision_through_any_member(): ...
def test_links_are_checked_before_the_organizations_quota_and_any_provider(): ...      # N5, L5, TN7
def test_a_busy_store_on_the_workflow_run_read_refuses_before_any_provider_runs(): ...
def test_a_review_landing_after_the_read_does_not_change_the_decision(): ...          # Review Focus 3
def test_a_refused_or_unreadable_input_after_one_that_waits_carries_the_reason(): ...  # L11
def test_a_shadow_workflow_run_counts_a_step_shadow_mode_alone_held_as_settled(): ...
def test_a_shadow_step_another_hold_also_held_still_waits(): ...
def test_a_live_decision_after_a_refused_shadow_one_is_a_conflict(): ...              # M2
def test_under_a_pilots_hold_each_later_step_waits_behind_the_one_before(): ...        # M2: the stated limit
def test_a_workflow_run_at_200_decisions_refuses_the_next(): ...                       # Review Focus 6
```

- [ ] **Step 2: Run the tests.** Expected: unexpected keyword argument `after`.

- [ ] **Step 3: Implement, in this order inside `decide`.**
  1. `named(after)` runs first.
  2. With any ids:
     - Without a store, raise
       `MendariError("a decision links into a workflow run only where decisions are recorded")`.
     - After `check_writable()` and `ready_to_keep()`, and before the input check, the approval
       read, `admit_decision` and any provider, call
       `run_id, rows = self.store.workflow_run_rows(ids, agent_id=self.agent.id)` and
       `found = workflow_runs.link(ids, run_id, rows, digest=self.agent.digest, shadow=shadow)`.
     - `StoreBusy` propagates.
  3. Build `PolicyInputs(..., workflow_run=workflow_runs.caps(found))`. Refused and unreadable
     results are `lowered(..., workflow_runs.caps(found))` too (L11).
  4. Set `held_from`:
     - For a shadow decision, apply the same `PolicyInputs` with the `hold` string as it would be
       without its shadow note. That `hold` string itself does not change.
     - On a shadow decision's refused and unreadable paths, `held_from` is the outcome itself.
     - A live decision has none.
  5. Every result carries `workflow_run=found` and `held_from`.
  - **On the FHIR route,** the mapping and the R4 check come before the links, and nothing is spent
    before them.
  - **A shadow pilot started in the console is an operator's hold, not shadow mode** (M2). Under a
    pilot each later step waits behind the one before. A whole workflow is tried in shadow mode. A
    pilot that reads workflow runs is W3's.

- [ ] **Step 4: Run the tests again,** then `uv run pytest -m core` and
  `uv run pytest tests/test_caps_together.py tests/test_policy_reasons.py -q`.

- [ ] **Step 5: Commit.** `git commit -s -m "A decision links into its workflow run before anything is spent on it"`.

### Task 5: Every route that decides takes the links or refuses them

**Files:**
- Modify:
  - `src/mendari/server/shared.py` (RL5): `links`, `shadow_mode`, `refuse_links`, `DECIDES` and
    `NOT_CALLERS`.
  - `src/mendari/server/decide_routes.py`: the two decide routes and the CDS Hooks call.
  - `src/mendari/server/fhir_routes.py`: `$decide`.
  - `src/mendari/server/smart_routes.py`: `/api/smart/decide`.
  - `src/mendari/mcp.py`: `_decide`, `_shown`, and the tool's description.
  - `src/mendari/dashboard/overview.js`: the EHR panel's shadow advice (RL10).
- Test: `tests/test_workflow_run_routes.py` (new), `tests/test_two_organizations.py`,
  `tests/test_mcp.py`.

**Interfaces:**
- Consumes: `decide(..., after=)` and `decide_fhir(..., after=)` (Task 4).
- Produces:
  - **`links(request: Request) -> list[str]`.** It reads every `after` query value, then every
    `X-Mendari-After` line, split on commas (RL6).
  - **`shadow_mode(request: Request) -> bool`** (RL7, TM1, TL1). It reads every `shadow` query
    value and every `X-Mendari-Shadow` line, each stripped and lowercased.
    - **Shadow:** `1`, `true`, `yes`, `on`, `t` and `y`.
    - **Live:** `0`, `false`, `no`, `off`, `f` and `n`.
    - **Anything else, an empty value included, is a `422`.**
    - It is shadow when any value is a yes, so a gateway's `0` never cancels a client's `1`. It is
      live when every value is a no, or when nothing is sent.
    - The header takes the query's words. So a header of `t` or `y`, read as live until now, means
      shadow (FL3).
  - **What the three routes that take links declare** (FL4, VN2). They declare both parameters for
    the API reference only, as text, never as `bool`. Both use the codebase's form for list
    queries, as `server/audit_routes.py` writes them:
    - `after: Annotated[list[str] | None, Query(description=...)] = None`;
    - `shadow: Annotated[str | None, Query(description=...)] = None`.

    `links` and `shadow_mode` still read the request itself.
  - **`refuse_links(request: Request) -> None`** is for a route that takes neither. It answers a
    `422` naming the routes that do take them, when the request carries any of:
    - any `after`;
    - a shadow yes;
    - a shadow value `shadow_mode` refuses.

    A shadow no decides as before.
  - **`DECIDES`** lists the routes that decide a caller's input, and whether each takes links.
    It equals `limits._DECIDES` plus the CDS hook (RL4).
    - **These take them:**
      - `POST /api/agents/{ns}/{name}/decide` and `.../fhir/decide`;
      - `/fhir/$decide`, which until now ignored the shadow header.
    - **These refuse them:** `/api/smart/decide`, and the CDS Hooks call `/cds-services/{id}`.
  - **`NOT_CALLERS`** names the work that decides no caller's input:
    - an evaluation;
    - a job's slice;
    - a store version's tests;
    - its proposed tests (`store_routes.py:727`);
    - a connection's check.
  - **The MCP tool:**
    - It accepts `"after"`, an array of at most 16 strings.
    - An empty array means no link (RL6).
    - `_shown` adds `workflow_run`.

- [ ] **Step 1: Write the failing tests.**

```python
def test_DECIDES_is_the_daily_caps_routes_and_the_cds_hook(): ...                # RL4
def test_every_route_running_an_agent_is_in_DECIDES_or_NOT_CALLERS(): ...        # RL4, from MODEL_WORK in tests/test_capacity.py
@pytest.mark.parametrize("route", DECIDES)
def test_each_route_takes_links_or_refuses_them_before_deciding(route): ...      # H2
def test_an_empty_after_is_refused_not_read_as_no_link(): ...
def test_after_sent_on_two_header_lines_takes_both(): ...                         # RL6
def test_a_shadow_yes_on_either_of_two_header_lines_is_shadow(): ...              # TM1: "0" then "1"
def test_a_shadow_yes_among_query_values_is_shadow(): ...                         # TM1: ?shadow=true&shadow=false
def test_a_shadow_value_neither_yes_nor_no_is_422_beside_any_other(): ...         # TM1: ?shadow=maybe&shadow=true; and "" (TL1)
def test_todays_query_words_still_work_in_any_case(): ...                          # TL1, VN4: t, y, True, by query
def test_the_header_takes_the_query_s_words_and_every_value_is_stripped(): ...    # FL3, FL4, VN4: t, y by header; " YES " by query and header
def test_the_api_reference_lists_after_and_shadow_on_the_routes_that_take_them(): ...   # FL4: /openapi.json
def test_a_shadow_no_on_a_route_that_refuses_decides_as_before(): ...             # RL7: "0" on a CDS call
def test_an_unknown_shadow_value_on_a_route_that_refuses_is_422(): ...            # TM1: "enabled" on a CDS call
def test_after_an_unknown_decision_is_404_and_records_nothing_and_spends_no_quota(): ...   # TN7: the guard's count still counts it
def test_after_another_agents_decision_is_refused_as_an_unknown_one_is(): ...
def test_after_decisions_of_two_workflow_runs_is_409(): ...
def test_after_17_decisions_or_a_full_workflow_run_is_422(): ...
def test_a_shadow_decide_after_a_live_decision_is_409(): ...
def test_fhir_decide_and_the_decide_operation_take_after_and_shadow_mode(): ...
# tests/test_two_organizations.py
def test_after_another_organizations_decision_is_refused_as_an_unknown_one_is(): ...   # Review Focus 1
# tests/test_mcp.py
def test_the_decide_tool_links_a_decision_and_shows_its_workflow_run(): ...
def test_the_decide_tool_refuses_another_organizations_decision_as_unknown(): ...      # RM2
```

- [ ] **Step 2: Run the tests.** Expected: the refusals answer `200`, and the helpers don't exist.

- [ ] **Step 3: Implement.**
  - Each route in `DECIDES` first calls either `links` and `shadow_mode`, or `refuse_links`.
  - The decide routes' docstrings say what `after` does, how it is refused, and where a workflow
    run is read.

- [ ] **Step 4: Run the tests again.** Then run
  `uv run pytest tests/test_server.py tests/test_mcp.py tests/test_capacity.py tests/test_fhir_*.py -q`.

- [ ] **Step 5: Commit.** `git commit -s -m "Every route that decides takes after and shadow mode, or refuses them"`.

### Task 6: FHIR: a Task names its workflow run, and the run is searchable

**Files:**
- Modify:
  - `src/mendari/standards/fhir.py`: `WORKFLOW_RUN_ID_SYSTEM`.
  - `src/mendari/standards/task_fhir.py`: `_version`.
  - `src/mendari/standards/terminology.py`: the NamingSystem `workflow-run-id`, beside
    `decision-id`.
  - The Task search (RM1):
    - `standards/search.py` and `standards/fhir_search.py`;
    - `core/audit/_decisions.py`: a `_DECISION_SQL` field bound twice;
    - `core/query.py`: its fields.
- Test:
  - `tests/test_task_fhir.py` and `tests/fixtures/fhir/task-versions.json`.
  - `tests/test_terminology.py`: its `UNRELEASED` table (L3).
  - `tests/test_fhir_search.py` (TL2): `PARAMETERS["Task"]`, `random_values`, `Seeded`, its seed
    and `TOKENS`.

**Interfaces:**
- Produces:
  - **The system:** `WORKFLOW_RUN_ID_SYSTEM = "https://mendari.co/fhir/NamingSystem/workflow-run-id"`.
  - **Every Task** gains
    `"groupIdentifier": {"system": WORKFLOW_RUN_ID_SYSTEM, "value": <its workflow run's id>}`.
  - **The search `Task?group-identifier=<system>|<a workflow run's id>`** finds what the rendered
    Tasks carry (RM1).
    - Its predicate is `workflow_run_id = ? OR (workflow_run_id IS NULL AND id = ?)`, never
      `COALESCE`.
    - On a store not yet migrated it is `id = ?`.

- [ ] **Step 1: Write the failing tests.**

```python
def test_a_task_names_its_workflow_run_by_group_identifier(): ...
def test_the_workflow_run_id_naming_system_is_served(): ...
def test_a_workflow_run_is_searched_by_its_id_and_a_members_id_finds_nothing(): ...   # RM1
def test_a_scoped_credential_with_task_search_reads_a_workflow_run(): ...
```

  In `tests/test_fhir_search.py` (TL2):
  - **`PARAMETERS["Task"]`** gains `("group-identifier", "group-identifier")`.
  - **`random_values`** gains a pool:
    - a run's id with the system;
    - a member's id with the system, which finds nothing;
    - a bare id;
    - another system;
    - the system alone.
  - **`Seeded`** holds the runs' ids and the members' ids, and the seed links decisions within each
    organization.
  - **`test_sql_finds_what_filtering_the_rendered_resources_finds`** then searches the parameter.
    Check that its `selective >= 45` still holds.

- [ ] **Step 2: Run the tests.** Expected: no `groupIdentifier`, and the search answers `400`.

- [ ] **Step 3: Implement, then refresh the pinned rendering.**
  - Render `task_versions(chain_item(), BASE)` into the fixture. `git diff` must show only
    `groupIdentifier` added.
  - Take `UNRELEASED`'s hash from the test's printout.

- [ ] **Step 4: Run the tests again.** Run
  `uv run pytest tests/test_task_fhir.py tests/test_terminology.py tests/test_fhir_*.py -q`.

- [ ] **Step 5: Commit.** `git commit -s -m "A FHIR Task names its workflow run, and a run is searched by group-identifier"`.

### Task 7: `GET /api/workflow-runs/{decision_id}`

**Files:**
- Modify:
  - `src/mendari/server/audit_routes.py`, beside `audit_record`, which passes `followers=True`;
  - `src/mendari/server/app.py`, where `review_queue` passes `followers=True` (FL2, VN3).
- Test: `tests/test_workflow_run_routes.py`, `tests/test_two_organizations.py`.

**Interfaces:**
- Consumes: `AuditStore.workflow_run` and `get(..., followers=)` (Task 3).
- Produces: the route `GET /api/workflow-runs/{decision_id}`.
  - **Tag and summary:** "Decisions"; "Read a workflow run".
  - **The id** may be any decision of the run.
  - **The answer** is what `workflow_run` returns, or
    `404 {"detail": f"unknown decision {decision_id}"}`.
  - **A scoped credential** gets the guard's `403`, as for `GET /api/audit/{id}` (ADR-0004). The
    guide sends it to FHIR (RL11).

- [ ] **Step 1: Write the failing tests.**

```python
def test_a_workflow_run_reads_whole_from_any_of_its_decisions(): ...
def test_an_unknown_decision_is_404(): ...
def test_a_workflow_run_holds_no_input_and_no_record(): ...
def test_a_scoped_credential_gets_the_guards_403(): ...                       # RL11
def test_the_record_counts_followers_and_the_decide_operation_reads_back_without(): ...   # RL2, TN1
def test_the_review_queue_says_how_many_decisions_follow_a_first_decision(): ...  # FL2, VN3
# tests/test_two_organizations.py
def test_another_organizations_workflow_run_is_404_as_an_unknown_one_is(): ...
```

- [ ] **Steps 2 to 5: See them fail, implement, see them pass, and commit.** The commit is
  `git commit -s -m "GET /api/workflow-runs/{id}: a workflow run's decisions, ids and states only"`.

### Task 8: The console's workflow run page, and what a reviewer sees

**Files:**
- Create: `src/mendari/dashboard/workflow-run.js`.
- Modify:
  - `main.js`: its import.
  - `skeleton.js`: a `"workflow-run"` entry.
  - `ui.js`: `export function workflowRunContext(item)` (TN3).
  - `review.js`: `reviewCard`, between the title row and `inputView`.
  - `audit.js`: the drawer, after the time and id line.
  - `style.css`: `.workflow-run-steps` and `.workflow-run-context`, tokens only (TN3).
- Test: `tests/browser/test_dashboard.py`, `tests/test_dashboard_contrast.py`.

**Interfaces:**
- Consumes: `GET /api/workflow-runs/{id}` (Task 7), and the items' `workflow_run` and
  `followed_by` (Task 3).
- Produces:
  - **`views["workflow-run"]`** at `#workflow-run/<id>`, with `agentless = true`.
    - **Heading:** "Workflow run", or "Shadow workflow run".
    - **Each step, in order,** shows `outcomeBadge`, its time, a link `#audit/<id>` with the short
      id, and, in a shadow run, whether it would have run automatically.
    - **Each step's state** (L10):

      | The step | Its state |
      |---|---|
      | AUTO | "Automated" |
      | BLOCK | "Blocked" |
      | pending | "Waits for a person" |
      | reviewed, label confirmed | "Confirmed by {reviewer}" |
      | reviewed, label changed | "Overridden by {reviewer}" |
      | a reviewed abstention | "Resolved by {reviewer}" |
    - **A truncated run** says that it is.
  - **`workflowRunContext(item)`** returns one of two lines, or `""`:
    - **With `workflow_run`:** "Part of a workflow run, after {links}: when this was decided,
      {states}.", then "See the workflow run".
    - **With `followed_by`:** "Starts a workflow run: 1 decision follows it." or "... {n}
      decisions follow it.", then the same link (M9, TN2).

- [ ] **Step 1: Write the failing browser tests,** with `mendari-test/triage` on `live_server`.

```python
def test_a_workflow_run_page_lists_its_steps_in_order_with_their_states(page): ...
def test_a_shadow_workflow_run_page_says_which_steps_would_have_run_alone(page): ...
def test_a_review_card_names_the_earlier_decision_it_waited_on(page): ...
def test_the_first_decision_of_a_workflow_run_links_to_it(page): ...             # FL2: on the review card and in the drawer
```

- [ ] **Step 2: Run the tests.** Run `uv run pytest -m browser tests/browser/test_dashboard.py -k workflow -q`.

- [ ] **Step 3: Implement,** taking the view's shape from `monitoring.js`.

- [ ] **Step 4: Run the tests again,** then `uv run pytest -m browser -q` and
  `uv run pytest tests/test_dashboard_contrast.py -q`.

- [ ] **Step 5: Commit.** `git commit -s -m "The console shows a workflow run, from every decision in it"`.

### Task 9: What a linked decision costs

**Files:**
- Modify:
  - `tests/test_round_trips.py`: `SCENARIOS`, and `Scenario.work`, `requests_of` and
    `check_answer` for the new kind (M8);
  - `tests/baselines/round_trips.json`.

**Interfaces:**
- Consumes: the decide route with `after` (Task 5).
- Produces: four scenarios. Each one first makes, unmeasured, the decision it follows.

  | Scenario | Measured decision | It follows | Compared with |
  |---|---|---|---|
  | `decide-after/open/off/AUTO` | `ex-01` | an AUTO `ex-01` | `decide/open/off/AUTO` |
  | `decide-after/open/off/HUMAN_REVIEW` | `ex-07` | an AUTO `ex-01` | `decide/open/off/HUMAN_REVIEW` |
  | `decide-after/signed-in/encrypt/HUMAN_REVIEW` | `ex-07` | a waiting `ex-07` (RL1) | `decide/signed-in/encrypt/HUMAN_REVIEW` |
  | `decide-after/open/off/CAPPED` | `ex-01` | a waiting `ex-07` | nothing |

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

- [ ] **Step 2: Write the baselines.**
  - Run `MENDARI_ROUND_TRIPS=update uv run pytest tests/test_round_trips.py -n0` on Mendari's own
    Postgres.
  - `git diff tests/baselines/round_trips.json` must show only the four new lines.
  - The 13 existing scenarios do not move. None of them is `$decide`: Task 7's test holds
    `$decide`'s read-back (TN1).

- [ ] **Step 3: Run the measures.**
  - `uv run pytest tests/test_round_trips.py`, direct and through the pooler.
  - `MENDARI_LOCK_RATCHET=check uv run pytest -n 6`.
  - `uv run python scripts/bench_chain.py --check tests/baselines/bench_chain.json`.

- [ ] **Step 4: Commit.** `git commit -s -m "A linked decision costs one read session more, and nothing under the lock"`.

### Task 10: The decision record and the documents

**Files:**
- Create:
  - `docs/decisions/ADR-0030-a-workflow-run-links-decisions.md` (check that the number is still
    free on main);
  - `src/mendari/dashboard/snippets/workflow-runs.sh`.
- Modify (L4, RL10, TL4):
  - **The landing:** `server/snippets.py`'s `FILES`, with the new file second; the `/docs`
    landing's slot in `server/landing.py`; and `dashboard/docs.html`.
  - **The nav:** `mkdocs.yml`.
  - **The guide:** `docs/guides/api.md` gains a section `## Workflow runs`, after
    `## Quickstart in three calls`.
  - **The spec,** `docs/spec/agent-manifest.md`:
    - §6: "and last the actions' cap" ends with the workflow run cap.
    - §12: a sentence on `workflow_run` and `shadow.held_from`.
    - §13.7: "applies, last, one more cap" is no longer last (TL4).
    - §14.5: three steps after the others, not two.
  - **`CLAUDE.md`:** the rule "**A workflow run only lowers automation** (ADR-0030)".
  - **`CHANGELOG.md`:** an "Unreleased" section.

- [ ] **Step 1: Write the ADR.**
  - **Status:** Accepted at the merge.
  - **Context:** spec §1 and the two poor shapes.
  - **Decision:**
    - the link, the workflow run and its order;
    - the refusals, every route that decides, and how shadow mode is read;
    - the record, the four columns and the partial index;
    - shadow runs and `held_from`;
    - the cap, which behaves as step 7's does, stated on its own terms;
    - `GET /api/workflow-runs/{id}`, `groupIdentifier` and the search;
    - the limits.
  - **Consequences:**
    - mark 3, and an older release refused;
    - `MAX_RUN` is held when a decision is linked, so N steps in flight can take a run to 199 + N,
      and a read says `truncated` past `MAX_READ`;
    - a shadow decision made before 0.3.0 reads as live;
    - a pilot's hold is not shadow mode (W3);
    - a scoped credential reads runs through FHIR;
    - with no organization set, a link is held to the organization its decision is recorded for.
  - **Alternatives:**
    - the design's B and C;
    - a caller's id as a run's id;
    - "case" as the word;
    - `created_at` as the order.

- [ ] **Step 2: Write the guide section,** with `workflow-runs.sh`: decide, decide again with
  `after`, then read the run. It also says:
  - how a caller waits: it reads the earlier decision, or its Task, until that settles;
  - that a step decided too early waits for its own review, and how to decide it again;
  - which credential reads what;
  - that a FHIR search takes the workflow run's id (RM1);
  - that a shadow pilot's hold is not shadow mode for a workflow run (M2, RL10).

- [ ] **Step 3: Write the changelog.** It says everything a one-decision agent may notice (RL10,
  TL1):
  - every Task's `groupIdentifier`;
  - `shadow` in a shadow decision's record and answer;
  - `workflow_run` in a linked decision's answer;
  - the five new keys on items;
  - `$decide` now taking shadow mode;
  - shadow mode now read from every value sent, any yes winning;
  - the shadow header takes the query's words, in any case:
    - `t` and `y`, read as live until now, now mean shadow (FL3);
    - a header that is neither a yes nor a no, read as live until now, is now refused;
    - the query's own words are unchanged, and a query value with spaces around its word, refused
      until now, is read (VN4);
  - `after` and shadow mode refused where a route doesn't take them;
  - the migration, and that going back from 0.3.0 means restoring a backup.

- [ ] **Step 4: Check, then commit.**
  - Run `uv run python scripts/check_doc_snippets.py`.
  - Run `uv run pytest tests/test_landing.py tests/test_doc_snippets.py tests -k "doc or adr or vocabulary or snippet or landing" -q`.
  - Run `uv run mkdocs build --strict`.
  - Then `git commit -s -m "ADR-0030 and the guide: a workflow run links decisions"`.

### Task 11: Ready to release (0.3.0)

Once the two independent reviews are clean, on the same branch, and once 0.2.2 is on PyPI.

**Files:**
- **The version:**
  - `pyproject.toml`, `src/mendari/__init__.py` and `uv.lock`;
  - docker-compose's five images;
  - the README's status line;
  - the CI guide's six action pins, and its `mendari-hq/mendari@v0.3.0` (`tests/test_ci_scaffold.py`);
  - the site install guide's image tag.
- **The changelog:** `CHANGELOG.md`, where "Unreleased" becomes "0.3.0".
- **The terminology pins:** `tests/test_terminology.py`, whose `UNRELEASED` entries move to the new
  version.
- **The older releases:**
  - `tests/support/older.py`: `RELEASES` gains 0.2.2 (`mark="mendari-engine/2"`). Take its wheel's
    name, address, sha256 and upload time from `https://pypi.org/pypi/mendari/0.2.2/json`.
  - Every text that names the older releases.

**Steps:**

- [ ] **Step 1: The bump.** Make the changes above, then run `uv run pytest -n 6` on SQLite and on
  Postgres.
- [ ] **Step 2: The older releases.** Run `uv run pytest -m older` on both.
  - 0.1.2, 0.2.0, 0.2.1 and 0.2.2 are each refused at `/3`.
  - `AT_THIS_MARK` is empty until a release writes `/3`, and the release notes say so.
- [ ] **Step 3: The pin.** Run `MENDARI_WRITE_PIN=1 uv run pytest -n 6`. `git diff tests/pins/`
  must then be empty.
- [ ] **Step 4: The rest.**
  - `uv run pytest -m browser`;
  - `MENDARI_SITE_E2E=1 uv run pytest tests/test_site_e2e.py -n0 -p no:cacheprovider`;
  - `uv run python scripts/check_doc_snippets.py`;
  - ruff, its format check, mypy and `lint-imports`.
- [ ] **Step 5: Commit and push.** `git commit -s -m "0.3.0: workflow runs"`, push, and see every
  check green. The merge and the release wait for the owner's go.
