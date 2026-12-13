# HTTP queue audit evidence

The [queue worker](../../../tests/support/bench_data_http.py) checks each GET
on a private database with one caller. The head just before the request must
match the end of the preceding interval. The first snapshot after the reply
reads the new events in sequence order, stopping at one more than expected.
Viewer pages, the default and capped pages, the summary and empty results
must append nothing. The summary may return only agent IDs and counts.

Each reviewer result needs exactly one `input.read` per decision, with the
session actor and the organization in the independent queue witness. The
original `output.held` and `action.proposed` events supply the note IDs in
chain order after checking the output names and action IDs against that
witness. Feedback notes stay out. Decision order within the interval can
vary by backend.

Only the GET runs on the request timer. Each sample discards setup and
evidence traffic before collecting its own database counters. The cell
combines those samples and keeps the maximum statements under lock. The
worker's wall time still includes validation.

The [offline controls](../../../tests/test_queue_read_evidence.py) use
three encrypted SQLite decisions, in-process HTTP and a simulated clock
and counter. They cover substitutions, duplicates and misplaced reads that
preserve run totals. The witness and report formats are unchanged. Earlier
reports retain their original evidence and cannot establish per-request
attribution. PostgreSQL and scale runs remain separate checks.
