# SPDX-License-Identifier: Apache-2.0
"""A workflow run's rules (`core/workflow_runs.py`): ids, order, earlier states, linking, caps."""

from __future__ import annotations

import uuid

import pytest

from mendari.core import workflow_runs
from mendari.core.spec import Outcome
from mendari.errors import AgentNotFoundError, WorkflowRunConflict, WorkflowRunRefused

AUTO = Outcome.AUTO
HUMAN_REVIEW = Outcome.HUMAN_REVIEW
ABSTAIN = Outcome.ABSTAIN
BLOCK = Outcome.BLOCK
DIGEST = "sha256:" + "a" * 64
OTHER_DIGEST = "sha256:" + "b" * 64
A = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
B = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"
C = "cccccccc-cccc-4ccc-8ccc-cccccccccccc"
D = "dddddddd-dddd-4ddd-8ddd-dddddddddddd"
E = "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"


def row(
    decision_id: str,
    created_at: str = "2026-12-04T00:00:00.000Z",
    *,
    outcome: Outcome = AUTO,
    review_status: str = "not_required",
    digest: str = DIGEST,
    after: tuple[str, ...] = (),
    held_from: Outcome | None = None,
) -> workflow_runs.RunRow:
    return workflow_runs.RunRow(
        id=decision_id,
        created_at=created_at,
        outcome=outcome,
        review_status=review_status,
        digest=digest,
        after=after,
        held_from=held_from,
    )


def test_named_keeps_the_first_of_each_id_in_order() -> None:
    assert workflow_runs.named([]) == ()
    found = workflow_runs.named([f" {A} ", B, A])
    assert type(found) is tuple
    assert found == (A, B)
    assert workflow_runs.named([f"\t{B}\n", f" {A} ", B, C, A]) == (B, A, C)


@pytest.mark.parametrize("empty", ["", " ", "\t\n"])
def test_named_refuses_an_empty_id(empty: str) -> None:
    with pytest.raises(WorkflowRunRefused) as caught:
        workflow_runs.named([A, empty])
    assert str(caught.value) == "after names an empty decision id"


@pytest.mark.parametrize(
    "bad",
    [
        "x",
        A.upper(),
        A + "0",
        "0" + A,
        "../etc",
        "12345678-1234-1234-8234-123456789abc",  # UUID version 1, not 4
        "12345678-1234-4234-7234-123456789abc",  # non-RFC-4122 variant
        "gggggggg-1234-4234-8234-123456789abc",
    ],
)
def test_named_refuses_a_malformed_id_and_never_echoes_it(bad: str) -> None:
    with pytest.raises(WorkflowRunRefused) as caught:
        workflow_runs.named([bad])
    message = str(caught.value)
    assert message == "after names something that is not a decision id"
    assert bad not in message
    assert workflow_runs.DECISION_ID.match(A + "\n") is None


def test_named_refuses_more_than_16_ids() -> None:
    sixteen = [str(uuid.uuid4()) for _ in range(16)]
    assert workflow_runs.named(sixteen) == tuple(sixteen)
    seventeen = [*sixteen, str(uuid.uuid4())]
    with pytest.raises(WorkflowRunRefused) as caught:
        workflow_runs.named(seventeen)
    assert str(caught.value) == "after names 17 decisions, more than 16"
    with pytest.raises(WorkflowRunRefused) as repeated:
        workflow_runs.named([A] * 17)
    assert str(repeated.value) == "after names 17 decisions, more than 16"


def test_ordered_never_puts_a_decision_before_one_it_follows() -> None:
    assert workflow_runs.ordered([]) == []
    # Ready roots in reverse order: sorted by (created_at, id), heapified before popping.
    ids = sorted(str(uuid.uuid4()) for _ in range(4))
    r0 = row(ids[0], "2026-12-04T00:00:02.000Z")
    r1 = row(ids[1], "2026-12-04T00:00:01.000Z")
    r2 = row(ids[2], "2026-12-04T00:00:01.000Z")
    r3 = row(ids[3], "2026-12-04T00:00:00.000Z")
    assert [item.id for item in workflow_runs.ordered([r0, r2, r1, r3])] == [
        ids[3],
        ids[1],
        ids[2],
        ids[0],
    ]
    # Later step stamped earlier still follows its parent.
    first = row(B, "2026-12-04T00:00:10.000Z")
    second = row(A, "2026-12-04T00:00:01.000Z", after=(B,))
    assert [item.id for item in workflow_runs.ordered([second, first])] == [B, A]
    # Diamond: D follows both B and C, even with an earlier timestamp and duplicate parent.
    # Newly ready children B and C are ordered by (created_at, id).
    c_lo, c_hi = sorted((str(uuid.uuid4()), str(uuid.uuid4())))
    root = row(A, "2026-12-04T00:00:05.000Z")
    branch_hi = row(c_hi, "2026-12-04T00:00:06.000Z", after=(A,))
    branch_lo = row(c_lo, "2026-12-04T00:00:06.000Z", after=(A,))
    branch_later = row(D, "2026-12-04T00:00:07.000Z", after=(A,))
    join = row(E, "2026-12-04T00:00:00.000Z", after=(c_hi, c_hi, c_lo, D))
    found = workflow_runs.ordered([join, branch_later, branch_hi, branch_lo, root])
    assert [item.id for item in found] == [A, c_lo, c_hi, D, E]
    # An after id outside rows is ignored.
    orphan = row(A, "2026-12-04T00:00:01.000Z", after=(str(uuid.uuid4()),))
    assert [item.id for item in workflow_runs.ordered([orphan])] == [A]


def test_ordered_keeps_every_row_of_a_cycle_and_ends() -> None:
    lo, hi = sorted((str(uuid.uuid4()), str(uuid.uuid4())))
    root = row(A, "2026-12-04T00:00:10.000Z")
    c_hi = row(hi, "2026-12-04T00:00:01.000Z", after=(lo,))
    c_lo = row(lo, "2026-12-04T00:00:01.000Z", after=(hi,))
    earlier = row(B, "2026-12-04T00:00:00.000Z", after=(B,))
    found = workflow_runs.ordered([c_hi, earlier, c_lo, root])
    assert [item.id for item in found] == [A, B, lo, hi]


def test_link_walks_a_ladder_of_200_in_linear_visits() -> None:
    # 199 rows is the largest run that accepts another decision (MAX_RUN is 200).
    ids = [str(uuid.uuid4()) for _ in range(199)]
    rows = []
    for index, decision_id in enumerate(ids):
        parents = tuple(ids[max(0, index - 2) : index])
        rows.append(row(decision_id, f"2026-12-04T00:00:{index:05d}Z", after=parents))
    found = workflow_runs.link((ids[-1],), ids[0], rows, digest=DIGEST, shadow=False)
    assert found.id == ids[0]
    assert found.after == (ids[-1],)
    assert [item.id for item in found.upstream] == ids
    # ordered handles a 200-row ladder cleanly too.
    two_hundred = [*rows, row(A, "2026-12-04T00:00:00199Z", after=(ids[-2], ids[-1]))]
    assert [item.id for item in workflow_runs.ordered(two_hundred)] == [*ids, A]


def test_link_refuses_a_full_run_before_looking_up_any_id() -> None:
    run_id = str(uuid.uuid4())
    rows = [row(run_id)] + [row(str(uuid.uuid4()), after=(run_id,)) for _ in range(199)]
    assert len(rows) == 200
    with pytest.raises(WorkflowRunRefused) as caught:
        workflow_runs.link((str(uuid.uuid4()),), run_id, rows, digest=DIGEST, shadow=False)
    assert str(caught.value) == f"workflow run {run_id[:8]} holds 200 decisions, the most one holds"


def test_link_refuses_unknown_ids_before_shadow_conflicts() -> None:
    shadow_row = row(A, outcome=HUMAN_REVIEW, review_status="pending", held_from=AUTO)
    missing = str(uuid.uuid4())
    with pytest.raises(AgentNotFoundError) as caught:
        workflow_runs.link((A, missing), A, [shadow_row], digest=DIGEST, shadow=False)
    assert str(caught.value) == "after[1] names no decision this agent may follow"


def test_link_takes_every_decision_it_follows_and_no_other_branch() -> None:
    missing = str(uuid.uuid4())
    root = row(A, "2026-12-04T00:00:01.000Z")
    b1 = row(B, "2026-12-04T00:00:02.000Z", after=(missing, A))  # outside id before valid parent
    c1 = row(C, "2026-12-04T00:00:03.000Z", after=(A,))
    d1 = row(D, "2026-12-04T00:00:04.000Z", after=(B, C))  # B seen before unseen C
    other = row(E, "2026-12-04T00:00:05.000Z", after=(A,))
    found = workflow_runs.link((B, D), A, [other, d1, c1, b1, root], digest=DIGEST, shadow=False)
    assert found.id == A
    assert found.after == (B, D)
    assert [item.id for item in found.upstream] == [A, B, C, D]
    assert found.to_dict() == {
        "id": A,
        "after": [B, D],
        "upstream": [
            {"id": A, "state": "settled", "version": "same"},
            {"id": B, "state": "settled", "version": "same"},
            {"id": C, "state": "settled", "version": "same"},
            {"id": D, "state": "settled", "version": "same"},
        ],
    }
    branch_only = workflow_runs.link((B,), A, [other, c1, b1, root], digest=DIGEST, shadow=False)
    assert [item.id for item in branch_only.upstream] == [A, B]


def test_link_marks_another_digest_as_another_version() -> None:
    older = row(A, "2026-12-04T00:00:01.000Z", digest=OTHER_DIGEST)
    same = row(B, "2026-12-04T00:00:02.000Z", digest=DIGEST, after=(A,))
    found = workflow_runs.link((B,), A, [older, same], digest=DIGEST, shadow=False)
    assert [(item.id, item.version) for item in found.upstream] == [
        (A, workflow_runs.OTHER),
        (B, workflow_runs.SAME),
    ]


def test_link_refuses_a_live_decision_after_a_shadow_one_and_the_reverse() -> None:
    expected = "a live decision cannot follow a shadow decision, nor a shadow decision a live one"
    shadow_row = row(A, outcome=HUMAN_REVIEW, review_status="pending", held_from=AUTO)
    live_row = row(B, outcome=AUTO, review_status="not_required", held_from=None)
    with pytest.raises(WorkflowRunConflict) as live_after_shadow:
        workflow_runs.link((A,), A, [shadow_row], digest=DIGEST, shadow=False)
    assert str(live_after_shadow.value) == expected
    with pytest.raises(WorkflowRunConflict) as shadow_after_live:
        workflow_runs.link((B,), B, [live_row], digest=DIGEST, shadow=True)
    assert str(shadow_after_live.value) == expected
    # Shadow after shadow works, and reads shadow-only hold as settled.
    found = workflow_runs.link((A,), A, [shadow_row], digest=DIGEST, shadow=True)
    assert found.upstream == (workflow_runs.Upstream(id=A, state="settled", version="same"),)


@pytest.mark.parametrize(
    ("outcome", "review", "held_from", "in_shadow", "state"),
    [
        (AUTO, "not_required", None, False, "settled"),
        (HUMAN_REVIEW, "pending", None, False, "waits"),
        (ABSTAIN, "pending", None, False, "waits"),
        (HUMAN_REVIEW, "resolved", None, False, "settled"),
        (ABSTAIN, "resolved", None, False, "settled"),
        (BLOCK, "not_required", None, False, "blocked"),
        (HUMAN_REVIEW, "pending", AUTO, True, "settled"),  # shadow mode alone held it
        (HUMAN_REVIEW, "pending", HUMAN_REVIEW, True, "waits"),
        (ABSTAIN, "pending", ABSTAIN, True, "waits"),
        (HUMAN_REVIEW, "resolved", HUMAN_REVIEW, True, "settled"),  # a reviewed shadow step
        (BLOCK, "not_required", BLOCK, True, "blocked"),  # a blocked shadow step
        (HUMAN_REVIEW, "pending", AUTO, False, "waits"),  # never settled for a live call
        (AUTO, "pending", None, False, "waits"),  # a review status AUTO never has
        (AUTO, "resolved", None, False, "waits"),
        (HUMAN_REVIEW, "not_required", None, False, "waits"),  # a review status it never has
        (ABSTAIN, "not_required", None, False, "waits"),
        (BLOCK, "pending", None, False, "blocked"),  # a BLOCK caps whatever its review
        (BLOCK, "resolved", None, False, "blocked"),
        (ABSTAIN, "pending", AUTO, True, "waits"),  # only HUMAN_REVIEW is shadow-held from AUTO
        (HUMAN_REVIEW, "not_required", AUTO, True, "waits"),
        (AUTO, "pending", AUTO, True, "waits"),
    ],
)
def test_the_state_the_workflow_run_cap_reads(
    outcome: Outcome,
    review: str,
    held_from: Outcome | None,
    in_shadow: bool,
    state: str,
) -> None:
    item = row(A, outcome=outcome, review_status=review, held_from=held_from)
    assert workflow_runs.state_of(item, shadow=in_shadow) == state


def test_caps_name_three_of_each_kind_then_how_many_more() -> None:
    ids = [str(uuid.uuid4()) for _ in range(5)]

    def link_of(items: list[workflow_runs.Upstream]) -> workflow_runs.RunLink:
        return workflow_runs.RunLink(id=ids[0], after=(ids[0],), upstream=tuple(items))

    # Exactly three: no "more" line.
    three_wait = [workflow_runs.Upstream(i, "waits", "same") for i in ids[:3]]
    assert workflow_runs.caps(link_of(three_wait)) == tuple(
        f"an earlier decision in its workflow run ({i[:8]}) waits for a person" for i in ids[:3]
    )
    # Four: three named, then "and 1 more" (singular).
    four_wait = [workflow_runs.Upstream(i, "waits", "same") for i in ids[:4]]
    assert workflow_runs.caps(link_of(four_wait)) == (
        *(f"an earlier decision in its workflow run ({i[:8]}) waits for a person" for i in ids[:3]),
        "and 1 more earlier decision in its workflow run waits for a person",
    )
    # Five: three named, then "and 2 more" (plural).
    five_wait = [workflow_runs.Upstream(i, "waits", "same") for i in ids]
    assert workflow_runs.caps(link_of(five_wait)) == (
        *(f"an earlier decision in its workflow run ({i[:8]}) waits for a person" for i in ids[:3]),
        "and 2 more earlier decisions in its workflow run wait for a person",
    )
    # Blocked: 4 and 5.
    four_blocked = [workflow_runs.Upstream(i, "blocked", "same") for i in ids[:4]]
    assert workflow_runs.caps(link_of(four_blocked)) == (
        *(f"an earlier decision in its workflow run ({i[:8]}) was blocked" for i in ids[:3]),
        "and 1 more earlier decision in its workflow run was blocked",
    )
    five_blocked = [workflow_runs.Upstream(i, "blocked", "same") for i in ids]
    assert workflow_runs.caps(link_of(five_blocked)) == (
        *(f"an earlier decision in its workflow run ({i[:8]}) was blocked" for i in ids[:3]),
        "and 2 more earlier decisions in its workflow run were blocked",
    )
    # Another version: 4 and 5.
    was_other = "was made by another version of the agent"
    were_other = "were made by another version of the agent"
    four_other = [workflow_runs.Upstream(i, "settled", "other") for i in ids[:4]]
    assert workflow_runs.caps(link_of(four_other)) == (
        *(f"an earlier decision in its workflow run ({i[:8]}) {was_other}" for i in ids[:3]),
        f"and 1 more earlier decision in its workflow run {was_other}",
    )
    five_other = [workflow_runs.Upstream(i, "settled", "other") for i in ids]
    assert workflow_runs.caps(link_of(five_other)) == (
        *(f"an earlier decision in its workflow run ({i[:8]}) {was_other}" for i in ids[:3]),
        f"and 2 more earlier decisions in its workflow run {were_other}",
    )
    # All three kinds together: waits, then blocked, then another version (a decision can be two).
    mixed = [
        workflow_runs.Upstream(ids[0], "blocked", "other"),
        workflow_runs.Upstream(ids[1], "waits", "other"),
    ]
    assert workflow_runs.caps(link_of(mixed)) == (
        f"an earlier decision in its workflow run ({ids[1][:8]}) waits for a person",
        f"an earlier decision in its workflow run ({ids[0][:8]}) was blocked",
        f"an earlier decision in its workflow run ({ids[0][:8]}) {was_other}",
        f"an earlier decision in its workflow run ({ids[1][:8]}) {was_other}",
    )


def test_caps_are_empty_when_every_earlier_decision_is_settled_and_the_same_version() -> None:
    found = workflow_runs.RunLink(
        id=A,
        after=(B,),
        upstream=(
            workflow_runs.Upstream(A, "settled", "same"),
            workflow_runs.Upstream(B, "settled", "same"),
        ),
    )
    result = workflow_runs.caps(found)
    assert type(result) is tuple
    assert result == ()
