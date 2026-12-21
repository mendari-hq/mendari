# ADR-0029: Every wait is bounded

## Status
Accepted

Decided on 2026-11-28, for wave E1 of the engineering program (`notes/engineering.md`), under
the owner's instruction to build it. It was drafted with
[ADR-0028](ADR-0028-an-older-writer-is-refused-by-the-database.md) and reviewed with it,
before any code, by an engineer who wrote none of it and who measured each default below. It
ships after 0.2.1, as 0.2.2, and changes no table: 0.2.2 can be taken back to 0.2.1.

It changes no decision in normal running. Under overload it refuses work that used to wait.

Amended by [ADR-0033](ADR-0033-fewer-round-trips-under-the-chains-lock.md) (2026-12-06): a
decision's record whose `COMMIT` is cut on the client is looked up by its transaction's id,
read as the chain's lock was taken. One the database kept is answered as recorded, one it did
not is tried again as a busy store's work is, and only where that cannot be told is it the
driver's error, a `500`, as below. Every other write's cut `COMMIT` stays as below.

Built on 2026-11-29 (wave E1b), test first. Where building it departed from the text below, or
said more than it did, the text was changed and "What building it found" says what and why.
Two engineers who wrote none of it then reviewed what was built, and what they found was fixed
before the release; four more checked the fixes in turn, and their findings were fixed too:
"What the reviews found" says what, and what was done.

## Context
Read from the code and measured on 2026-11-28:

- **Nothing bounds a wait on the database.** A writing transaction takes one advisory lock,
  which every organization shares, and holds it until it commits. No lock, statement or
  idle-transaction timeout is set but in `ping`. A writer that stalls with the lock (a frozen
  serverless instance, a connection half open) stops every write in every organization for
  as long as the server keeps its connection.
- **The counters a decision writes are not bounded either, and they are not reads.** The
  daily budgets, the rate buckets and the record of a job's run are writes to hot rows in
  sessions that take no lock of ours. Reproduced: with one writer stalled on a budget's row,
  four `consume` calls waited with no end and held all four connections; a read then waited
  9 s, until the stalled writer was ended; readiness failed.
- **A waiting writer holds a connection.** The pool has four, for reads and writes.
- **Slow model calls take every thread.** Every route is a blocking function on the default
  pool of 40 threads, and so is the admission check before each. Forty decisions waiting on
  an upstream leave no thread for liveness, the review queue or a hold; in open mode
  liveness also does database work.
- **A stop.** The server does wait for requests in flight (checked: a decision in flight at
  the signal was answered and recorded 5 s later, and new connections were refused at
  once). What cuts them is the container's 10 s, since the site's compose file gives no
  grace period. The server does not say it is not ready meanwhile, and a decision's own
  deadline (120 s) is longer than any stop will wait.

## Decision

1. **Every transaction begins with its bounds** (Postgres).
   - A session opens with one statement on an autocommit connection: `BEGIN` at its
     isolation level, then, for that transaction only, how long it may wait for a lock, how
     long one statement may run and how long it may sit idle. An exclusive session takes the
     chain's lock in the same statement; a snapshot is `REPEATABLE READ, READ ONLY` in it.
   - Checked on Postgres 16, directly and through PgBouncer 1.26 in transaction mode: the
     settings hold inside the transaction and end with it; a wait behind a held row ends
     with SQLSTATE 55P03 and a long statement with 57014, and the connection is used again;
     an idle transaction is ended by the server (25P03), the pool discards its connection,
     and the lock is free. A plain session makes the same round trips as today; an exclusive
     one and a snapshot make one fewer.
   - Defaults: 5 s for a lock (`MENDARI_DB_LOCK_WAIT_S`), 30 s for a statement
     (`MENDARI_DB_STATEMENT_S`), 15 s idle (`MENDARI_DB_IDLE_S`). A verification (the chain's,
     the registry's, the agent store's), an export (the events, the administrative events,
     the feedback) and what a store's open changes (a migration, the tables and indexes it
     makes) are named (`long=True`) and take a longer bound, 10 minutes, for a statement and
     for idle time: a verification hashes between its statements, and an index on a large table
     takes its time. The open's reads of the mark and the catalog have the ordinary bounds, so a
     cold start whose database stops answering there is refused within the statement's bound
     and the client's margin, and its platform starts it again; the open raises its bounds with
     its first change, in that statement's round trip. The schema lock at start waits 60 s, since cold starts take it in turn; then
     the open's waits for a table are the lock's bound, a migration's among them, so 0.2.1's
     own bound on a migration's wait is this one setting now, not a second. The schema's lock
     is the chain's (one advisory lock), so an open (a cold start, a command of the command
     line) waits for a busy chain those 60 s, not the 5 s of a write. An open whose schema is
     current makes only what its catalog says it lacks, most often nothing, so it waits for no
     table: `CREATE INDEX IF NOT EXISTS` takes its table before it finds the index there.
   - SQLite keeps its busy timeout, read from the lock's setting.
   - On the client too. Every connection is made with a bound on making it (the connection's
     bound) and with TCP keepalives and a user timeout, so a peer gone without a word (a host
     down, a network cut) is given up in about a minute, idle in a pool or not. A server, or a
     pooler, that stops answering with its connection open (frozen, stuck) still has its kernel
     acknowledge, and sends none of the errors its bounds would: each statement, `BEGIN` and
     `COMMIT` is ended on the client past its bound and 5 s more, and the pool's check of a
     connection when the wait for one ends (half a second at least, so that a connection that
     answers is never cut), its connection's socket shut down. The work is
     refused as `StoreBusy`, but a
     `COMMIT` so cut, whose outcome is unknown, which fails as the driver says. Off, a
     statement's bound is off on the client too.
   - Each bound has an off value, 0, so that one that proves wrong in production can be
     taken off without a release. Off sends no bound at all: the database's own setting (a
     role's, a database's) holds.

2. **Readers never wait behind the chain's writers.** A process has two pools for each store:
   four connections for reads (`MENDARI_DB_POOL`) and two for exclusive sessions
   (`MENDARI_DB_WRITERS`). Taking a connection waits 30 s at most, as today
   (`MENDARI_DB_CONNECT_WAIT_S`); the 5 s is for the lock. The counters a decision writes are
   plain sessions on the readers' pool, so readers may still wait behind them, bounded
   ("What building it found": counters behind a stalled row).
   - Two, not one. Measured with eight callers: one writing connection costs 21 to 28% of a
     process's rate of writes and about 30% of its p50; two cost nothing (204 against 209
     decisions a second on the same machine, 13.2 against 13.2 with the database 5 ms away).
   - 30 s, not 5. Measured with the database 5 ms away and 32 decisions reaching `record`
     together in each of three processes: with one writer and 5 s for a connection, 23 of 96
     were refused with no writer stalled; with two and 30 s, all 96 were recorded, the
     slowest in 7.2 s.

3. **A wait that runs out is one error,** `StoreBusy`, which a route answers with 503 and a
   `Retry-After` drawn between 1 and 3 s. A fixed time would bring back together the callers
   that failed together.
   - A `503` with a `Retry-After` tells its caller to send the request again, so it answers only
     a request that kept nothing. The backend records what each request's route commits (a
     transaction that wrote: on SQLite the rows it changed, on Postgres its statements' command
     tags, the server's own answers), whatever thread it runs on; a write the request makes
     again harmlessly when it is sent again (a count of what it spends, this process's record
     of an agent it serves, an evaluation job's step, a scheduled job's progress, a read of an
     input, recorded as the read it is, an alert's delivery, a database's marks) is no part of
     it. A job's step is all it writes (its claim, a slice's cases and their usage, its report
     and its state): sent again, a job takes up its next step, nothing it kept is done twice,
     and nothing it paid for is paid for again unasked. A slice ended early keeps every case it
     decided whole (point 4), so sent again it pays at most for the case it was deciding; where
     that case had calls paid for, or a save could not keep the cases it paid for, its refusal
     carries no `Retry-After` and `"paid_again": true` and says what advancing again pays for,
     and the job atomically stores a pause marker in `claim` (`"paused:..."`, `claimed_until`
     NULL, no schema change) as it releases its claim so no client — not even a held console's
     already-invited 15 s follow-up, a second window, a reload, or a resend — advances it
     without sending `{"pay_again": true}`. That holds for each of them, the report's too: a job with every case kept and no
     report (the call that kept the last of them met a busy store there) has nothing left to
     decide, so the next call claims and runs no slice and writes the report, its question order
     the job's own agent's. A request that kept something and then meets
     a busy store is answered `PartlyDone`: a `503` with no `Retry-After`, which says that it
     changed something, and the security log says `store.partial`.
   - A route that can say what it did says it in its own shape: a CDS order hook that recorded
     some of its orders answers `200` with their cards and a card naming the orders it did not
     decide; a store's new version and a registry's publish, review, recall and deletion are
     answered from what their transaction wrote; an upload in parts, and a dataset, keep their
     parts until the version or the dataset is kept or refused; a read that answers once the
     work is kept is tried again for ten seconds (`read_back`), its first try given 2 s at least,
     as the record it answers is (point 8). A secret shown once (an API key, a publisher token, a
     site's ticket secret, an invitation's token, an access token, a session's id) is answered
     from the write that keeps it, never from a read after it: a read the store refused would
     leave the secret kept and never shown.

4. **A decision that was paid for is not thrown away.**
   - A record that meets a busy store is tried again, with a wait drawn at random, for as
     long as the decision's own deadline allows: its result is in memory, and the model has
     been paid. Every wait of a try ends by that instant too, read again before each try and
     each wait (a stop's drain, once it comes), but for the pool's check of a connection it
     hands out, which has half a second at least (point 1), so a try begun just before the
     instant may end that much past it; and the first try has 2 s at least: a decision whose
     remote call was cut at its deadline reaches its record then.
   - If it is still refused, what the decision used (calls, tokens, cost) is written to the
     ledgers anyway, the answer is a 503 that says the decision was not recorded, and the
     security log says so (`decide.unrecorded`). The number of those is reported with every
     wave: the target is 0.
   - A remote call whose daily budget the store is too busy to count is not made: its provider
     fails as one that cannot answer does (`unavailable`), and the decision, recorded, goes
     to a person, where the calls already made for it would otherwise be thrown away. Its
     organization's quota and the deployment's budget are counted in one transaction, so a call
     that either refuses, or a busy store, spends neither.
   - An evaluation, or an evaluation job's slice, that the deployment cut short is never kept,
     and makes no call after the cut, nor reads its store for one: an evaluation counts a
     missing answer as wrong, and a case that does not automate as no automated miss, so its
     report would read safer than the agent is. Whose failure a failed call is follows one rule:
     a failure Mendari knows for certain arose on its own side is the deployment's, and one it
     cannot tell from the service's own is the agent's. The deployment's: its store too busy to
     say what a call needs (its daily budget not counted, its organization's connection for the
     agent or the allow-list not read: `store_busy`); the process told to stop (from the signal
     a run makes no new call, and a run under way at the signal is not kept, since the drain
     refuses or cuts its calls as `timeout`, which nothing tells from the agent's own time); a
     daily count it keeps run out (the deployment's budget, `budget_exhausted`, or the
     organization's evaluation quota, `quota_exhausted` on `eval_<type>`: `count_ran_out`); its
     connections to the services it calls all in use, or its lookups of their names
     (`connections`: the next point); its host refusing what a connection needs at every address
     of the service's name, with an error no choice of the service's (its DNS records, its
     addresses, its answers, its timing) can lead it to give (a file descriptor, buffers,
     memory, a thread: `resources`; `providers/http.py` says why of each, and why not
     `EADDRNOTAVAIL`, which a host with IPv6 switched off gives for any IPv6 address a service's
     DNS names); its own way out failing (its egress proxy out of reach, before the destination
     is named to it, or outbound settings that make no client: `outbound`); and its own account
     at a party that is not the agent under evaluation, an `llm` variant's model provider called
     with the deployment's key, refused (the key, `credential_unavailable`; the credit,
     `insufficient_credit`; the account's rate limit, `rate_limited`, where a run could not wait
     it out: below), or one of its credentials
     found wanting before any call: a key its settings lack, or hold in a form no header can
     carry (`MENDARI_AGENT_TOKEN`'s among them), or the token an organization saved for the
     agent's connection that its keys cannot open (`unreadable`). None of them says anything of
     the agent. The agent's: what a live decision of the same case would meet alike. That is
     every answer of the agent's own service, whatever its status and whoever holds the token it
     is called with (an organization's connection, the deployment's `MENDARI_AGENT_TOKEN`),
     since a service could otherwise void the runs it does badly in by refusing them; every
     answer of its model provider but a refusal of the deployment's account (a `529`, an answer
     that is not one); every answer of an egress proxy to the tunnel, whatever its status (its
     verdict on where the call was going, and where that is, the service's DNS says: a guard
     answers a destination it denies `403` or `407` alike); every other failure of the
     connection (refused, reset, its TLS, an address this host cannot route to, a name that does
     not resolve, or whose lookup did not answer in time), the failure of the first address that
     gave a verdict standing for a name's, never a later address's; its time under the bounds it
     is served with (its own timeout and the decision's deadline); the case (`invalid_input`);
     and how it is set up here (`not_configured`, `invalid_endpoint`): a report that counts them
     says what a person would see live. `tests/test_failure_sides.py` holds every exception
     httpx raises and every status to the rule, and each refusal of Mendari's own through both
     its clients. Every place the deployment stops a call marks the run (`providers.base.Run`,
     one mark), and a marked run makes no call from then on: a single run's report (the route's,
     `mendari eval`'s) is one whole and is never kept, and what the calls made used is in the
     usage ledger. A job's slice keeps the cases it decided whole before the case it was cutting,
     drops that one, and gives its claim back, so the next call (another instance's, after a
     stop) takes it at once and pays at most for that case again (below: a slice never throws
     away a case it decided whole). The refusal says what to do, and who does it. A busy store's
     is a `503` with a `Retry-After` (`EvaluationUnrecorded`: run it again in a moment), and so
     are a stop's and those of connections all in use or a host short of what one needs
     (`EvaluationCut`: run it again, on another instance or in a moment); a count's is a `429`
     with one until local midnight (raise the budget or the quota, or run it again tomorrow),
     and an account's rate limit's a `429` with the provider's own time (a minute where it named
     none); the deployment's way out, a key, its credit and a sealed token are a `503` with
     none, since asked again soon each fails the same until a person acts (whoever runs the
     deployment, or an administrator who sets the token again). A job's slice whose case under
     way had calls paid for carries no `Retry-After` whatever cut it: advanced again, the job
     pays for those calls again, so nothing sends it again by itself, and its words say so. The
     security log says `eval.unrecorded` with the wait or the reason (`stop`,
     `budget_exhausted`, `quota_exhausted`, `connections`, `resources`, `outbound`,
     `credential_unavailable`, `insufficient_credit`, `rate_limited`, `unreadable`; `time` for a
     slice's own time part-way through a case). The connection check is a run too: a call the
     deployment stopped is refused the same way, never "it could not answer". A report that was
     paid for is kept as a decision's record is (`mendari eval --db`'s too): tried again until
     the deployment's decision deadline (a slice's cases, while its claim holds), else its usage
     is written, the answer is a `503` and the security log says `eval.unrecorded`; a slice's
     save that cannot complete keeps none of its cases, and where their calls were paid for its
     `503` carries no `Retry-After`. A job's calls are in the usage ledger, each slice's with its
     cases, the case it dropped included.
   - No call waits for a connection of Mendari's own, so no call's service is charged such a
     wait. Every remote call of a process goes out through a pool the process shares (the
     deployment's client, and the one connections set in the console are called through), and
     each holds a connection for every call the process's slots admit at once (point 6): an
     evaluation asks eight cases at once (`EVAL_WORKERS`) and a hook one, so
     (`MENDARI_MAX_DECISIONS` less the slots the hooks keep) times eight, and those slots, which
     is 228 by default; with no bound on the work at once, the threads times eight; a command,
     its `--workers`. A call that finds every connection lent fails at once (`connections`), the
     backstop of a bound that holds. The pools held 64 and 32, so a ninth evaluation at once (a
     fifth, through connections set in the console) could wait for one, and a wait that
     outlasted its call's timeout failed as the agent's `timeout` and was kept. A call's own
     time, its timeout, begins when it has its connection (connecting, or its first write on one
     kept alive), never when it asks its pool; its decision's deadline, and a stop's drain,
     bound the whole, as for a live decision. A slot is taken when the work is admitted, before
     its deadline begins, and is never waited for (point 6).
   - In a run, a decision's deadline counts the agent's side only. The other waits before a call
     are Mendari's as well: the daily budget's count, the organization's connection for the
     agent, the deployment's allow-list and its key are read before the call begins, and a wait
     there that runs out is `store_busy`. Where the count reaches an organization's quota the
     deployment says so on the call's path too, its alert posted to the webhook and recorded: all
     the budget's hook does is such a wait, wherever a provider calls it (in a job's slice, held
     to the slice's time: below). One that does not run
     out (a pooled connection waited for ten seconds, inside its bound) marks nothing, and a
     deadline that counted it left the service less than its time, or none: past the deadline the
     call that was never made failed as `timeout`, the agent's, in a run that was kept. A live
     decision's deadline is one clock, and stays one: its caller, and its platform, wait on the
     whole of it, and so does a person who checks a connection. Nobody waits on one case of a run
     (an evaluation, a job's slice, and each figure below), so there each such wait is timed, and
     the deadline's instant moves by what it took (`providers/deadline.py` `ours`): the service
     has the time a live decision gives it on a free store, whatever the store took, and a
     `timeout` in a kept run is the service's own. No threshold says how slow a store may be. A
     case's latency in a run counts the agent's side only as well, so a report says how long the
     agent took. Nor is any of it spent from a bounded agent's second. An agent from a registry
     or the agent store has one second of the deciding thread's CPU for its patterns and schema
     checks (ADR-0009), past which its rules stop and the decision goes to a person; a run's
     waits are stepped on that thread (0.1 to 1.2 ms of its CPU a second waited, and a call's
     time waiting for its turn has no bound but the run's length), so the rules could stop for
     nothing the agent did, in a run that was kept. What a block of Mendari's own takes of that
     thread's CPU, and what a try the account turned away takes, is given back to that budget, in
     a run and in a live decision alike: the second is the agent's patterns', never Mendari's
     waiting. Two things that are not the agent's are still counted there, as before this
     record. One is a garbage collection that falls on the deciding thread inside the budget's
     block. A server's full collection takes about a hundredth of the second (9 to 11 ms with its
     agents loaded and 100,000 objects alive), so it can only tip a decision whose agent already
     uses nearly all of it, and taking it off would change which decisions automate: a decision
     for after 0.2.2. The other is the pace of a thread that has just slept. The second is CPU
     time, and the first milliseconds of work after a sleep take a thread several times what
     they take it otherwise (a slower core, nothing of its own cached), after a wait of
     Mendari's as after a model's own answer. A wait's own steps are given back to under a third
     of a millisecond whatever its length (0.003 to 0.27 ms, for waits of 0.01 to 65 s, the
     longest one wait, whose steps took the thread 0.01 to 66 ms). The call made after the wait
     and its answer read, 0.15 ms where the thread did not sleep, took 0.3 to 6.4 ms; reading
     the answer of a model that took 20 s, with no wait at all, 0.2 to 4 ms where it takes 0.1
     (one machine, at loads of 1 to 26, no faster idle than busy). That is one piece of work at
     the pace of a thread just woken: it varies from one wait to the next, and is not counted by
     the second waited, as the steps were. A run also looks for a stop, or a mark, once a call's
     budget is counted, since the count is a wait during which either may come: a call so counted is
     not made. So a run the deployment cut may have counted, against the day's budget and the
     organization's quota, one call for each of its workers that it never made (eight, for a
     server's evaluation); the usage ledger counts only calls made, since a marked run makes no call
     it would be billed for.
   - A run waits its own model account's rate limit out. A model provider's `429` on the
     deployment's account says nothing of the agent, and says when to ask again. A live decision
     asks once more, after 2 s at most, and goes to a person. A run ended at the first such
     refusal threw away every answer it had, began again from nothing at the same pace, and was
     billed for each try: an account one call short of a dataset never finished an evaluation,
     by any road. So in a run a call the account turns away waits the provider's own time and
     asks again, as often as it takes (`providers/pace.py`): the time its refusal names, or half
     a second, doubling, where it names none. One wait is 65 s at most, what a limit counted by
     the minute can name; a call's waits in all, three such windows; past either the run is cut
     (`rate_limited`), with the provider's own time, never as `timeout`: a limit counted by the
     hour or the day is not waited for. From the first refusal the run asks that account one
     call at a time, none before the provider's time and none waiting for that time outside its
     turn, until a window passes with none turned away: calls that wake together at a window's
     opening race, and with eight at once on an account that admits one, some call loses often
     enough to reach any bound. A call's bounds count the waits it was told, never its time in
     the queue. The pace is the run's own: two runs on one account race each other as two
     clients do, and neither holds the other. None of these waits is the service's time (they
     move the deadline as the store's do), and each ends within a twentieth of a second at a
     stop or at a mark, the call not made. Every answer of the agent's own service stays as it
     was, its `429` too: asked once more after 2 s at most, inside the deadline, in a run as
     anywhere, since a service that could start a wait would choose how long its run takes.
   - What bounds a run's waiting is the road it is on. A command (`mendari eval`) has no platform
     over it: it waits as long as a limit counted by the minute takes. A request has a caller
     holding it open and a platform that may end it: the evaluation route waits for its account
     130 s in all, two such waits, then is cut with the provider's time, its usage written, and
     says how many calls the account answered, so that fewer cases can be asked for. That
     patience is the request's, whichever of its runs waits: a draft's tests are a run for its
     behaviour tests and one more for each dataset of accepted proposals, and they share it. A
     job's slice waits a refusal out where the wait ends inside its own 20 s. Past that, a
     refusal of a case's first call ends the slice with nothing paid for that case: the cases
     before it are kept, and the slice says the provider's time, after which the job goes on:
     beside the job's progress where it kept cases (`retry_after`), as `JobWaiting`, a `429`,
     where it kept none. The console waits it out either way, so the next slice's call is
     answered. A refusal part-way through a case, which has calls paid for, is waited out for 130
     s in all, where the case, its wait made, still ends inside the slice's own time (below).
     Where it does not fit, the case is dropped with its usage written, and the answer is
     `JobCaseUnfinished`, a `429` with no `Retry-After` and `"paid_again": true`; the job also
     stores a pause marker atomically in `claim` (`"paused:..."`, `claimed_until` NULL) so every
     advance without `{"pay_again": true}` (a held caller's follow-up, a second window, a reload,
     or a resend) receives the same refusal and decides nothing until a person explicitly confirms
     paying again. A job thus gets to its end, each call paid for once, or stops at such a
     refusal: it never pays for the same calls again unasked, whatever ends a slice (below). And
     it counts each of its calls once, as one run does, however its slices fall.
   - A slice's claim covers the slice, always. Another call that asks for the job finds the
     slice held for as long as its claim runs, and a claim that runs out is the next call's to
     take, which decides the same cases again and pays for their calls again. So no slice
     outlives its claim: a slice is one request, and has a time of its own from its call's first
     look at the job, 290 s (`SLICE_REQUEST_S`): what the platform lets one request take
     (`REQUEST_LIMIT_S`: Vercel ends a function at 300 s, its `maxDuration`) less 10 s for what
     the request does around the slice (sign-in, its rate limit and its slot before; its answer
     after). Its claim holds the job for exactly that, and is never renewed, and every wait of
     the slice ends inside it, leaving the case under way its agent's whole deadline and the
     slice's last steps their room (8.5 s: the count of a call it gave up given back, the reads of
     its cases' inputs chained and its cases kept, each a first try of a wait, 2 s and the pool's
     check of a connection half a second more, `WAIT_ROOM_S`, and a second for the work between):
     a case is started only where its agent's whole deadline, a first try of a wait for its own
     first waits (2.5 s: its first call's count, its connection's read) and that room still fit
     (re-check 8, R8-1: a case begun at the edge had nothing for its own waits, and another
     count holding the day's row for 20 ms cut the slice); each wait of Mendari's own on the
     database (its reads, the counts and reads before each call) ends by what is left
     (`deadline.agents_left`, `db.within`), and one whose bound was what the slice's time left,
     not the store's own, and which ran out, is that time's (`OutOfTime`), never a busy store's:
     the slice ends at the case under way (below); a wait for the model account is made only
     where it fits and leaves the case a first try of a wait after it; and the alert a reached
     quota posts on a call's path is waited for no longer than what the slice's time leaves less
     a first try of a wait (`db.time_left`), its post going on, on a thread of its own, recorded
     when it ends. A deadline counts the agent's side only in a run, so a case's time is its
     agent's deadline and Mendari's waits, each of them bounded but not in all: what bounds them
     in all is the slice's time, which is the claim's. Renewing the claim before each case to
     cover that case's worst case comes to the same, since the worst case of every case reaches
     the slice's end. The arithmetic against the platform's limit: with the deadline at its
     default (120 s) a slice starts cases for its first 20 s, and its last, begun at 20 s, ends by
     140 s and Mendari's waits, with up to 130 s of waiting for the account part-way through it:
     270 s, inside the slice's 290 s with its 8.5 s of last steps, and the request inside
     Vercel's 300 s; without waits for the model account every case there has over two minutes
     for its own database waits, whereas once a case has waited for its model account part-way
     through (up to 130 s past the slice's first 20 s, plus up to 20 s inside them) its later
     database waits have only what is left of the slice, down to `WAIT_ROOM_S` (2.5 s) — at any
     deadline from about 129 s for a lock wait (5 s), and even at the default 120 s (about 12 s
     left at least) for a connection or statement wait (30 s). At the longest deadline a deployment may set (270 s) a slice starts
     cases for its first 9 s only (290 less 8.5, 2.5 and 270), and a wait for the account
     part-way through a case has no room left (`JobCaseUnfinished`, `time`); at any deadline, a
     slice whose first reads left no time for one case starts none, gives its claim back, and
     says so (`short_s`, with the same 15 s to wait). So the longest one
     call can hold a job is that one figure, 290 s, and a call that finds the slice held is told
     when that claim ends (`held_s`): it ends the slice at the latest, and the console waits for
     it and no longer. A call is counted against the day's budget and its organization's quota
     before it is sent, and the one the account turned away, which ended the slice and which the
     slice did not wait for, was never answered and is made again in a later slice: its count is
     given back when the slice ends, from the quota and the budget in one transaction, on the day
     it was counted. A quota sized to a job's own calls carries it through a rate limit.
   - A slice never throws away a case it decided whole (re-check 8, R8-2: a slice the
     deployment cut kept none of its cases, though their figures were the agent's own, and its
     `503` with a `Retry-After` was sent again by the console within 15 s, the next slice paying
     for those cases' calls again, unasked). Whatever ends a slice before its time and its first
     20 s (its account's limit; its own time; a store busy past its own bound; a stop's drain;
     connections all in use; a host short of what a connection needs; a daily count; its way out;
     its own account refused), it keeps the cases it decided whole before the case it was
     deciding, and drops that one only, its calls counted in the usage ledger: the reason a run
     cut short is not kept, that its figures would count the call the deployment stopped as an
     answer that failed, holds of that case and of none before it. A case is decided whole when
     its decision returns with its run not cut and, where the process was told to stop, before
     the stop's drain ended (a call under way at the signal is cut at the drain's end, which no
     failure tells from the agent's own time). A save that cannot complete keeps none of the
     slice's cases, as it cannot. No answer invites a resend that would pay again: where
     advancing again pays again for calls already paid (a case dropped part-way through, cases a
     save could not keep), the answer carries no `Retry-After` and `"paid_again": true` and its
     words say what advancing again pays for, and the job records a pause marker atomically as it
     releases its claim so no client — including a held console's 15 s follow-up — advances it
     again without `{"pay_again": true}`; the console sends `{"pay_again": true}` only on the
     very first request of an explicit press made after showing that refusal (never on any
     automatic retry or subsequent slice). A slice ended early that paid for nothing it cannot
     keep keeps its `Retry-After` where its cause has one. The slice's own time
     is not a busy store: a wait it ended, at a case's first call, ends the slice with a wait to
     ask again (`short_s`, nothing of that case paid for); part-way through a case,
     `JobCaseUnfinished` (`time`, a `503`). A single run's report (the evaluation route, `mendari
     eval`) is one whole, and a run cut short stays unkept. One test holds the rule over every
     way a slice can end early, through the route on both databases and in the console
     (`tests/test_slice_ends.py`, `tests/browser/test_slice_ends.py`).
   - Every figure computed from an agent's answers is a run, not only an evaluation: an agent's
     behaviour tests (`mendari test`, a draft's tests, a store's proposed results), a written
     evaluation (the agent's calls and the judge's), a probe (its writer's calls too) and a
     calibration's fit. Each kept what it had when the deployment stopped a call, and none read
     only stricter for it: a test that expects no automation passed, a text not asked for read as
     one the agent could not write, an output the judge was not asked about left its agreement
     and could turn a withheld figure into a published one, a variant not asked read as one left
     to a person, and a temperature was fitted on the cases let through. Each is refused now as
     an evaluation is, and waits its model account out as one does. One rule holds the family:
     every place in the package that asks a decision or a provider is inside a run or named with
     why it is none (`tests/test_figures_are_runs.py`).
   - A name's lookup is held to its call's time. The system's resolver cannot be ended from
     outside, and httpx's bound on connecting does not cover it: a resolver that did not answer
     held a call 10.0 to 10.1 s in the release image (glibc's 5 s, twice), past the call's
     timeout and its decision's deadline. A lookup runs on a thread of its own now, held to what
     remains of its call (5 s where a connection's address is set, outside any call) and left to
     end on its own; every call for one name waits on the one lookup under way, and as many
     names are looked up at once, each with a call waiting on it, as calls may be made. A lookup
     nobody waits on any more is left to end on its own, and counts against the threads left to
     end (four times those names), never against the names calls may begin; and setting a
     connection's address looks its name up apart, under a small cap of its own, its route
     counted at a person's pace, so that no one setting addresses takes the lookups calls need.
     Past them, or with no thread to be had, a call fails at once, Mendari's own (`connections`,
     `resources`), and setting a connection's address is a `503` to send again
     (`LookupUnavailable`), never a refusal of the address. A lookup begun that did not answer
     in time is the name's (`timeout`): its resolver cannot be told from the name's own servers.
   - What a decision reads once its models have answered, its hold and, for an agent from a
     registry, its organization's approval, is taken as the stricter answer when the store is
     too busy to say (a hold; not approved): the decision, recorded, goes to a person.

5. **A hold is tried until it holds.** A hold is a chained write and meets the same bounds.
   The route that sets one, and the break-glass `mendari automation hold`, try again for up
   to 60 s before they answer that they could not: stopping automation is the one write that
   must not be shed. The break-glass reads what the database holds (with the deployment's
   bounds, asking whether a table holds a row, never how many) and opens its store in each try,
   each of their waits ending with the minute. A stop ends the route's tries with its drain.

6. **Slow model calls cannot starve the rest.**
   - The thread pool's size is set, not inherited (`MENDARI_THREADS`, 40).
   - At most `MENDARI_MAX_DECISIONS` pieces of work that call a model run in a process at
     once (32 by default, and never more than the threads less 8). It covers every route
     that runs an agent or calls an agent's service: the decide routes, the FHIR ones, CDS
     Hooks, a SMART launch's decide, `$decide`, an evaluation and an evaluation job's slice,
     a draft's tests and the proposed results, and the connection check.
   - One more is refused at once with 503 and a `Retry-After`, once sign-in has said whose it
     is and before the rate limit and the daily cap, so that a refusal spends none of the
     caller's rate or of its day's allowance. It is not queued: a queue hides overload from
     the caller and holds what the caller would retry elsewhere.
   - Where a deployment has more than one organization, each may hold half of the slots at
     most (`MENDARI_MAX_DECISIONS_PER_ORG` sets another share). One organization whose own
     service hangs would otherwise hold them all for a deadline's length. A process knows of
     more than one when it starts with more than one organization's record (memberships
     mode), or once work has been asked for by more than one.
   - CDS Hooks keep four of the slots for themselves (a quarter, where there are fewer than
     sixteen): an EHR does not retry a hook. The other routes share the rest, 28 by default,
     and a hook takes one of the rest when its own are taken.
   - A slot bounds how many decisions are in hand, not whose runs next. A trial, off unless
     `MENDARI_TURNS` is set (`core/turns.py`), makes a busy organization's decisions wait their
     turn while another's run. It refuses nothing itself (the slots may fill sooner), each wait
     is bounded (1 s, and 5 s over one decision), and the decision's deadline moves by it.
   - The slots admit more than a process should run at once: the 32 share one interpreter with the
     event loop, which refuses the next, and on slow machines it refused late behind them. So 8 of
     the admitted decisions run at once whoever asks (`MENDARI_DECISIONS_AT_WORK`; never more than
     the work at once; 0: no limit), and the rest wait in their slots, with the same waits. Decided
     on 2026-12-21 from a trial whose rule was written first (`mendari-late-cure/1`, 42 jobs): the
     refusals' limit failed in 26 of 126 runs without it and in none with it, for 98.1% of the
     throughput, or 95.4% over two processes with the database 5 ms away. Fewer slots (12) cured
     it as well, and accepted 38% of the work when the agent answered 300 ms later.
     A remote call and work that is no request for a decision do not count towards the 8, nor do
     sign-in and the checks after it, so that a replay or a refusal there does not wait. With
     `MENDARI_TURNS` set, one whose key the process has seen does, before sign-in, 1 s at most.
     A hook in a slot kept for it never waits, but counts while it runs, and so does a decision
     whose wait ran out. With the slots off (`MENDARI_MAX_DECISIONS=0`) there is no limit unless
     one is set: no thread is kept free then, and those waiting to go on could hold the threads
     that those let start need.
   - A slot is given back when its work ends, however the request ends: answered, as its
     answer starts (a caller slow to read the body holds none meanwhile), refused, failed or
     cut. A client that goes away does not end it: a thread cannot be stopped, so the slot
     stays held until the work is done, since what is bounded is the threads.

7. **Liveness has a route of its own,** `GET /api/health/live` (and `HEAD`), answered on the
   event loop with no thread, no credential and no database. `/api/health` is unchanged. The
   site's compose file, its daily jobs, the image's own check and the Kubernetes example ask
   the new one whether the process is alive; the status checks say that liveness probes do.

8. **A stop.**
   - The site's compose file gives the container the drain plus ten, each from its `.env`
     where the rest is set (`MENDARI_DRAIN_S`, 30 s, and `SITE_ENGINE_STOP_GRACE`, 40 s, unless
     set). The Kubernetes example waits five seconds before the signal (a `preStop` hook) and
     gives the pod those, the drain and ten more.
   - On the stop signal the server takes no new connection: the server library closes its
     listener at once, so readiness cannot be asked either, and an instance is taken out of
     its balancer before it is signalled. Kubernetes does so itself, as it signals the pod,
     whatever readiness says; the wait before the signal covers the time that takes to reach
     every node.
   - The deadline of each decision in flight is clamped to what is left of the drain, so that a
     decision ends as a recorded one with a failed provider and not as a cut connection. An
     evaluation, or a job's slice, makes no new call from the signal, and one under way then is
     not kept (point 4): its calls cut by the drain are not the agent's failures. What starts
     after the signal waits what is left of the drain at most: a remote call, a retry, each step
     of a connection, each piece of an answer, every wait on the database (a decision's record's
     first try, the write of what an unrecorded one used, the first try of the read that answers
     kept work, `read_back`, and a job's claim given back, 2 s at least: the last steps of work
     kept or cut at the drain's end, which the six seconds below cover; the pool's check of a
     connection half a second at least, point 1), a hold's tries. What is under way keeps the
     time it began with: a call its own timeout (an agent's service 15 s, an LLM 30 s, unless a
     manifest says more), at most its decision's deadline, which every attempt of a call is held
     to; and a wait on the database its bound (on Postgres a free connection's or a statement's,
     30 s; a lock's, 5 s, SQLite's too). Neither a wait for a pooled connection nor SQLite's
     wait for its lock can be ended from outside it, and by default the first is as long as the
     drain, so ending statements at the stop would not shorten the drain a deployment needs: the
     drain is at least the longest of them. `mendari serve` refuses a drain the operator set
     shorter, naming the call or the wait, and says so of the default (30 s), with what to set,
     and starts: a deployment that never set a drain starts as it did. A wait whose bound is off
     (0) is the database's own, which may have none, so no drain covers it: `mendari serve`
     names each such bound at start, and says so, and starts (the off value is the lever for a
     bound that proves wrong in production, and the database may bound the wait itself).
   - `mendari serve` waits for the work in flight the drain and six seconds more (a request's
     two last steps at most, each its first try's 2 s and the pool's check of a connection's
     half a second, and a second to answer), then cancels what is left, whose callers get no
     answer of Mendari's, and the security log says how many requests it cut (`stop.cut`); with
     no drain (0), as long as it takes, as before. A request cut while its route's thread runs
     ends only when that thread does (`server/guard.py`, `to_its_threads_end`): it holds its
     slot until then, and its caller is told nothing before, so no answer says nothing was kept
     while the work may still commit.

## What it costs

- **Decisions:** none changes in normal running, and the demo agent's evaluation is the
  same. Under a stop, a decision in flight may end sooner, with a provider that failed, and
  so go to a person where it would have automated.
- **Refusals that were waits:** a request beyond the bound, or one that meets a busy store,
  gets a 503 where it used to wait. A caller has to retry: the 503 says when (`Retry-After`),
  and nothing of the request was kept, so a retry is safe (one that kept something is never
  answered so: point 3). Mendari's own callers retry after it,
  three tries in all (`mendari/retrying.py`, the console, the Hub, the site's daily jobs). Until wave E4
  gives requests an idempotency key, a retry after a decision was recorded and its answer lost
  is a second decision, as it is today: no caller of Mendari's sends again a request whose
  answer never came.
- **Round trips:** none added, and one fewer for each exclusive session and snapshot; a
  remote call counted against its organization's quota and a daily budget, one session where
  there were two; a store's new version and a registry's publish, review, recall and deletion,
  one session fewer (answered from their transaction). Ending a wait on the client sends
  nothing, and neither does recording what a request committed.
- **Connections:** six for each store in a process, where there were four; twelve where the
  registry is served from the same process. Each pool of connections to the services Mendari
  calls holds up to 228 by default (point 4), where they held 64 and, for connections set in the
  console, 32: opened only as calls need them, and at most 32 and 16 kept alive. Each is a file
  descriptor, which a host with a low limit on open files refuses (`resources`).
- **Evaluations:** one whose call the deployment itself stopped is refused, where it was kept
  as the agent's, and so is every other figure made of an agent's answers (point 4): a refusal
  where there was a report that read other than the agent is. At its model account's rate limit
  a run waits and finishes, where it was cut at the first call turned away, kept nothing, and was
  billed for each try. What that costs, by the road:
  - A command (`mendari eval`, `test`, `probe`, `calibrate`, `written`) takes as long as the
    account's pace: its calls over the calls the account answers a minute, in minutes. Ctrl-C
    ends its waits at once.
  - The evaluation route waits for its account 130 s in all, then answers `429` with the
    provider's time, nothing saved, what the account answered billed and counted. After a
    refusal it asks one call at a time for a minute, so such a run takes longer than its cases
    over eight.
  - A job advances at the account's pace: a slice may last its 20 s, the case under way, and
    130 s of waiting part-way through it, all inside its own time, 290 s (`SLICE_REQUEST_S`),
    which its claim covers. A case that makes more calls than the account answers in that time
    stops the job with a refusal a person must act on. At the limit a job costs one refused call
    a window beyond its own calls, unbilled and counted against nothing: the call by which a
    slice learns its account is closed. A caller that advances the job before the time it was
    told costs itself one more each time, counted against nothing either. A call that finds the
    job's slice held by another call is told to ask again in 15 s, and when that call's claim
    ends, and the console waits: a job advanced from two places goes at the pace of the one that
    has its slice, and the other waits up to 15 s longer than it need for a slice that was free.
    Where the decision's deadline is set long, a slice has less of its time to start cases in
    and to wait for its account: at 270 s, the longest, it starts cases for its first 9 s and
    waits for its account part-way through a case not at all, so a job of quick cases takes more
    slices (more of the agent store's writes) and one at its account's limit stops at a case it
    had paid calls for where a shorter deadline would wait. A slice killed (its process gone)
    holds its job for its claim, up to 290 s from its first look, where it held it 120 s, and 250
    s where it had waited. A slice ended early by the deployment keeps the cases it decided
    whole and pays again at most for the one it was deciding; where that one had calls paid
    for, a person advances the job again, where the console sent the refusal again by itself
    and paid for every case of the slice again.
  - Live decisions on the same key pay for it. While a run waits at its account's limit the
    account is at its limit, and a live decision's call there is turned away, asks once more
    after 2 s at most, and the decision goes to a person: for as long as the run takes, where a
    cut run took one window. An account that answers 30 calls a minute and an evaluation of 200
    cases, three calls each, run by `mendari eval` or as a job: before, the run was cut inside
    its first minute with 30 calls billed and nothing kept, live calls were turned away for what
    was left of that minute, and no number of tries finished it; now it finishes in about 20
    minutes with 600 calls billed once, and for those 20 minutes a live call finds the minute's
    30 spent as often as the run spends them. (By the route the same evaluation is cut after its
    130 s of waiting, some 90 calls answered, and says so.) Whoever runs the deployment gives evaluations a key of their own (`mendari
    eval` reads the same settings: another account behind `AI_GATEWAY_API_KEY` or
    `LLM_API_KEY`), runs them when live traffic is low, raises the account's limit, or caps an
    organization's evaluation calls a day (`eval_llm`). Asking one call at a time after a
    refusal is all Mendari does to leave live calls room: nothing tells one instance's run of
    another instance's live decisions.
  - A `529`, the provider's own overload, stays the agent's and is tried twice at most, and a
    live decision is unchanged: a refusal fails its provider and the decision, recorded, goes to
    a person.
- **Settings:** ten, each with a default, in the operations guide with how to choose them, and
  in each deployment's files with its default (a test holds them to the code). Each wait has an
  off value (0), and so do the work at once and its share, each of which holds without the
  other; the pools and the threads are sizes.
- **Complexity:** the Postgres backend manages its transactions itself instead of leaving
  it to the driver, a thread of each process ends, on the client, a wait the database
  cannot, and a name's lookup runs on a thread of its own, which is left to end on its own.

## Consequences

- A deployment that was overloaded and slow becomes overloaded and explicit: 503s with a
  time to retry, and `store.busy`, `decide.shed`, `decide.unrecorded` and `eval.unrecorded`
  in the security log.
- The console meets a 503 on a review or a hold where it used to wait. It asks again after
  the `Retry-After`, three tries in all within 15 s, and only then says so and offers to try
  again: a review refused keeps every verdict and says it was not recorded, with the server's
  words ("try again in a moment"); a hold refused says the same and keeps its form.

## What building it found

Built on 2026-11-29, test first, in two halves: points 1 to 5, then points 6 to 8 and the
words, the second left unrun when its engineer's session ended. Another engineer took it over,
reviewed every file of both halves, closed what was missing and measured the whole. The text
above says what was built. Where it says more than the record's first text, this is why:

- **The schema's lock is the chain's** (point 1). They are one advisory lock, so an open (a
  cold start, a command of the command line) waits for a busy chain the 60 s the schema's lock
  is given, not the 5 s of a write. Seen when the break-glass hold, opened while another
  instance held the chain 1.5 s, waited that long in its open and then held at once.
- **A long read is long when idle too** (point 1). A verification hashes between its
  statements and an export pages through the chain, so 15 s idle would end them: they take
  10 minutes for a statement and for idle time, and so does what an open changes, as it makes
  or migrates a schema (its reads of the schema have the ordinary bounds: the second re-check,
  below). Off is no bound at all, the database's own setting then holds.
- **What a decision reads once its models have answered** (point 4). It reads its hold then
  (from the database whenever the five-second cache misses) and, for an agent from a registry,
  its organization's approval (always from the database). A busy store there was a plain 503:
  the decision was thrown away with nothing of its usage written and no `decide.unrecorded`,
  the case point 4 rules out. Either read that meets a busy store is now taken as the stricter
  answer (a hold; not approved), and the decision, recorded, goes to a person, as one does
  whose remote call's budget could not be counted (which the build also added to point 4).
- **The break-glass hold** (point 5). The record named the route. `mendari automation hold`
  is the incident runbook's first move, so it is used when the store is busiest, and it gave
  up at the first refusal. It is tried for the same minute now, and says so.
- **Where the bound on work is checked** (point 6). Not before the admission check: a share
  for each organization needs to know whose the work is, which sign-in says. The slot is taken
  after sign-in and before the rate limit and the daily cap, which is what the record wanted:
  a refusal spends neither.
- **What the bound covers** (point 6). Reading every route found two more that run an agent
  than the record named: an evaluation (`POST /api/agents/{namespace}/{name}/evals`) and a
  draft's tests (`POST /api/store/versions/{digest}/tests`). A test now places every route the
  server mounts, as work that calls a model or as known to call none, and fails on a route
  added in neither.
- **CDS Hooks' slots** (point 6): four, or a quarter of the slots where there are fewer than
  sixteen, so that the other routes always keep some.
- **A slot outlives its client** (point 6). A thread cannot be stopped, so a client that goes
  away leaves its work running, and its slot held, until the work ends: what is bounded is the
  threads. A request refused, failed or cancelled after it took its slot gives it back; the
  first build could keep one for good when a request was cancelled during its admission.
- **Liveness is `GET` and `HEAD`** (point 7). Anything else sent to its path meets every check,
  as on every route: the first build let every method through ahead of the origin check.
- **Going back on the site** (point 7). The site's rollback changes the engine's image and keeps
  this release's compose file and daily jobs, and no release before 0.2.2 has the route: its
  engine never turned healthy, and nothing depending on it started. Seen when the end-to-end
  test installed the released 0.2.0 under this template. The site's healthcheck and its jobs ask
  liveness, then `/api/health` when that fails; an engine that is down fails both. A Kubernetes
  rollout taken back restores the probe with the image.
- **The stop** (point 8). `mendari serve` runs uvicorn's server itself, to begin the stop at
  the signal, and waits for the work in flight the drain and six seconds more (point 8).
- **Ten settings, not nine** (What it costs): each wait has an off value, the pools and the
  threads are sizes.
- **Counters behind a stalled row, under load** (points 1 and 2, measured). The counters a
  decision writes (a daily budget, a rate limit's bucket, a quota) are plain sessions on the
  readers' pool. The design review's reproduction is bounded now: four waiting behind a frozen
  holder of a budget's row are refused at 5.0 s, and a read then answers in 4.8 s. Under load
  (eight callers counting in a loop, the holder frozen with its transaction begun with these
  bounds), the database ends the holder at 15.0 s, the idle bound, and reads take 0.08 s at
  most after it. But while it holds, the waiters take the readers' connections in turn: reads
  waited up to 10.0 s, and readiness's read (3 s) failed three times in those 15 s. What was
  without end is bounded; it is not yet apart. Keeping a connection back from such writes for
  reads, or giving them a pool of their own, is left to wave E3, which takes the write path
  apart (`notes/engineering.md`).

Its numbers, before (0.2.1, `main` at `9fbb4306`) and after, on one machine (10 cores, macOS),
Postgres 16.15 in a container, PgBouncer 1.26 in transaction mode in front of it:

| | 0.2.1 | 0.2.2 |
|---|---|---|
| Round trips of a request, each of the 13 scenarios of `tests/test_round_trips.py`, straight and through PgBouncer | as its baseline | one fewer each (its one exclusive session); none more |
| A signed-in decision automated: round trips, in all and under the chain's lock | 30 and 10 | 29 and 10 |
| Statements under the chain's lock, over the whole suite (98 sites; the most at one, 67) | as its baseline | the same at 96 sites; a store's open (the engine's, the registry's) 9 to 8 |
| Decisions a second, straight to Postgres, the database 0, 1 and 5 ms away (one caller, eight, eight over two processes) | 0 ms: 88.5, 163.4, 189.4; 1 ms: 15.9, 56.7, 59.4; 5 ms: 5.0, 14.2, 14.6 | 0 ms: 90.4, 168.9, 197.0; 1 ms: 16.5, 56.8, 57.6; 5 ms: 5.2, 14.2, 14.4 |
| The same through PgBouncer | 0 ms: 76.9, 151.3, 172.9; 1 ms: 15.7, 55.2, 58.5; 5 ms: 5.0, 13.9, 14.1 | 0 ms: 79.3, 158.3, 176.4; 1 ms: 15.7, 56.6, 56.7; 5 ms: 5.1, 14.4, 14.3 |
| The demo agent's evaluation (`mendari demo`) | 326 of 600 automated | 326 of 600, its output the same |
| A writer behind a lock holder frozen with `SIGSTOP` (bounds of 1 s for the lock, 3 s idle) | waits without end | refused at 1.01 s on Postgres, 1.13 s on SQLite; a reader answers in 6.5 ms and 1.2 ms; on Postgres the next writer has the lock 3.02 s after the freeze, when the database ends the holder |
| Saturation: three processes, 32 callers on each, the database 5 ms away, 20 s (a script built from the benchmark's own parts) | 360 decisions answered, every one recorded; none refused; p99 8.3 s, the slowest 10.4 s | 387 answered (362 through PgBouncer), every one recorded; 120 (133) refused at once for want of a slot, each its `decide.shed`; p99 5.9 s (6.4 s), the slowest 6.2 s (6.7 s); `decide.unrecorded` and `store.busy`: none |

Decisions a second are `scripts/bench_chain.py`'s, measured alternately, 0.2.1 then 0.2.2, twice
at a quiet moment (the machine's load 4 to 5 on 10 cores), each figure the mean of the two; a
third pair, taken while another program loaded the machine, is left out. 0.2.2 is ahead with
one caller (0.4 to 3.7%: a round trip fewer) and with eight in one process (0.1 to 4.7%). With
eight over two processes it is behind at 1 ms (3.1%, straight and through PgBouncer) and at
5 ms straight (1.6%): the two writers a process keeps leave the chain's lock idle a little more
often between holders, the order the design review measured for two writers (204 decisions a
second against 209). The
benchmark's own check holds 0.2.2 to 0.2.1's baseline. Its baseline was not written again:
five quiet runs of 0.2.2 spread too widely where one caller decides with the database 1 ms
away (15.3 to 20.6 a second, as the delay the proxy really added varied from 1.33 to 1.58 ms),
and a baseline taken from them would loosen every row's check from 20% to 33%. The round trip
0.2.2 gains is held exactly by the round trips' own baseline (`tests/test_round_trips.py`).

## What the reviews found

Two engineers who wrote none of the change reviewed it once it was built: one for correctness
under load and failure, one for what it promises callers, safety and operators, and what it
costs. Neither found a path where a busy store lets a decision automate, or where a refused
decision carries or keeps an agent's text. They found thirteen and nine defects, three of them
the same. Each was fixed test first, and the text above says what the fixes made true.

- **A busy store taken for a failure of the work.** Fifty-eight places caught every Mendari
  error to make an answer of their own, and so made one of a wait that ran out: an evaluation
  job failed for good, a promoted store agent a `404` kept five seconds, a draft's tests, a job
  and a comparison a `422`, the registry a `500`, an agent's connection that could not be read a
  token that does not open (and the decision recorded so). A busy store, a store that writes
  nothing and a full process now share one base, `Unavailable` (a `MendariError` still), let
  through ahead of every such catch or answered on purpose; `tests/test_unavailable.py` holds
  the package to it.
- **An evaluation that a busy store made look safe.** A call whose budget could not be counted
  failed as `unavailable`, and an evaluation counts a case that does not automate as no
  automated miss: with the store busy, the triage fixture's twelve cases all abstained, its four
  automated critical misses left the report, and the report was saved as the agent's. An
  evaluation that cannot count a call's budget now makes no further call and is never kept: its
  route answers `503` and saves nothing, a job's slice is tried again, and the figures are a free
  run's. A paid evaluation whose save meets a busy store is tried until its deadline; then its
  usage is written and the answer says it was not kept (`EvaluationUnrecorded`,
  `eval.unrecorded`).
- **The open behind one stalled writer.** `CREATE INDEX IF NOT EXISTS` locks its table before it
  finds the index, so while one stalled writer held a row of a counter's table every open (a
  cold start, the break-glass hold) failed at the lock's bound, and queued that table's writers
  behind it. An open of a current store runs only what its catalog says is missing, and the
  break-glass hold tries its open again with the hold, for the minute.
- **A database that stops answering.** Every bound was the server's, and a frozen server
  enforces none: a read waited 20 s, until the database was unpaused. Every connection now has
  a connect timeout, keepalives and, on Linux, a user timeout, which end a dead peer in about a
  minute. A frozen server or pooler still acknowledges TCP, so a watchdog thread shuts the
  socket of a statement past its bound and 5 s: the work is refused as busy and the pool
  discards the connection. Refused at 2.01 s (an idle connection) and 7.0 s (a statement in
  flight), straight and through PgBouncer; twelve reads during a 20 s freeze all answered by
  4.0 s, liveness answering throughout. A `COMMIT` cut so is the driver's own error, its outcome
  unknown, and is not tried again. About 0.8 µs a statement, and no round trip.
- **A record past its deadline.** A record's tries end by the decision's deadline, read again
  before each, so that a stop's drain moves it, with 2 s at least for the first: a 3 s deadline
  was answered after 8.0 s, and is now about 3 s.
- **The stop.** "Not ready while draining" could never be seen: the server takes no new
  connection from the signal. Point 8 now says so; the Kubernetes example waits 5 s before the
  signal; `mendari serve` refuses a drain shorter than the longest call an agent served there
  makes; work cut at the drain's end is logged (`stop.cut`).
- **Callers.** Nothing told a caller to try a `503` again, and the repository's own callers did
  not. Each now asks again only a `503` that carries a `Retry-After`, once it has passed, three
  times in all, and never a request whose answer did not come (wave E4 gives requests a key):
  the registry's client, the sandbox's worker, the console and the Hub site; the site's daily
  jobs five times, 3 s apart.
- **Shapes and settings.** The OAuth token endpoint answers a busy store as OAuth does
  (`temporarily_unavailable`), the FHIR routes with an OperationOutcome (`transient`; a store
  that writes nothing, `no-store`; work kept in part, `processing`), the sign-in and launch
  pages with a page; CORS lets a CDS client read `Retry-After`. The work bound turned off with a
  share set starts; a share that can never be reached is refused at start. The ten settings are
  in each deployment's files with their defaults.
- **Smaller.** The command line's probe is bounded and reads `EXISTS`. The organization's quota
  and the deployment's budget are counted in one transaction, so a refusal counts neither.
  Store jobs write their remote calls' usage, and `mendari written round create` keeps its paid
  judge run on a busy store. "Readers never wait behind writers" says what is true: behind the
  chain's writers.

**The re-check.** A third engineer checked the fixes, and found every finding closed but for
narrow residues, and six defects more, which were fixed test first:

- **Every way a busy store stops an evaluation's call** (R1). An `agent` variant reads its
  organization's connection before its budget is counted, and a busy store there stopped the
  call as well, unmarked: the run was kept as the agent's. Every place a busy store stops a
  call now makes one failure, `store_busy`, which marks the run, and a marked run calls and
  reads nothing more and is never kept (a rule over the package holds every such place to it).
  The connection check a busy store stops is a `503`, not "it could not answer".
- **A `503` with a `Retry-After` after work was kept** (R2). A CDS order hook recorded an order,
  met a busy store at the next, answered `503`, was sent again by the sandbox's retrying client,
  and recorded the first order twice; an upload and a registry publish were kept, then read back
  busy, answered `503`, sent again and told `409`; the registry's review, recall and deletion
  had the same shape. Point 3 says what holds it now, by a machine: the backend records what
  each request commits, and no answer with a `Retry-After` follows a kept write
  (`tests/test_kept_work.py` holds every route of the engine and of the registry to it, and that
  nothing else sets the header). A probe over the whole suite (on SQLite) listed every route
  that opens a session after its work wrote: 44. Twelve had written only what a request sent
  again repeats harmlessly (an agent's deployment record, an input's read, an evaluation job's
  step, a scheduled job's progress), now marked so; each of the other 32 is answered in its own
  shape, from what it wrote or from a read tried again, or, where what it used cannot be used twice (a
  sign-in's state, a launch, a token request's assertion), `PartlyDone`.
- **The drain's check** (R3). It counted each call's own timeout, though every attempt is held
  to the decision's deadline, and it stopped a deployment upgraded from 0.2.1 whose agent may
  call for more than 30 s, which set no drain (none could). It counts what bounds a call now,
  refuses only a drain the operator set, and says of the default what to set; the one-machine
  install's drain and grace period are its `.env`'s, no longer fixed in its compose file.
- **`mendari eval --db`** (R4) saved once: it keeps its run as the route does.
- **A late try** (R5). The pool's check got only what was left of a try begun close to its
  instant, and cut healthy connections: with the database 5 ms away and 3 ms left, 10 of 20
  reads lost one. Measured from 1 to 300 ms away, a floor of half a second loses none, and a
  frozen server is still given up within it.
- **Waits under way at a stop** (R6). Measured with a drain of 0.5 s: a lock's wait under way
  ended 1.7 s after the signal, a free connection's 2.7 s, a statement at its own end, before
  and after the fix; a wait begun after the signal took its whole bound (2.0 s, 3.0 s) and now
  ends with the drain (0.5 s), as point 8 says. The first kind cannot be ended from outside
  psycopg_pool's own wait, nor SQLite's, and by default lasts as long as the drain, so the
  drain is sized to it: `mendari serve` counts the longest such wait beside the longest call.
- **The break-glass's probe** (N1) ran once, before the hold's tries: it is tried with them, and
  each try's waits end with the minute, where an open could wait the schema's lock 60 s.

**The second re-check.** A fourth engineer checked those fixes, found each closed, and found
two defects more and six places where the record and the code disagreed. The owner then asked
for everything known to be fixed before the release, the residues the re-check had left as they
were among them. Each was fixed test first:

- **An evaluation the deployment cut short** (S1). At a stop the drain refused or cut an
  evaluation's calls as `timeout`, and nothing marked the run: the route and a job's slice kept a
  report that read safer than the agent is (the calm agent's 12 automated cases and 4 urgent
  misses saved as 0 and 0), as an evaluation's budget or quota that ran out part-way was kept,
  by design. Point 4 now draws the line between the deployment's failures and the agent's, one
  mark holds every way the deployment cuts a run short (a busy store, a stop, a daily count), and
  the refusal says what to do (`EvaluationCut`: run it again after the stop, or raise the budget
  or the quota). The re-check's reproduction is a test, the route and a job, on both databases.
- **A read-back past the drain** (S2). Every wait begun after the drain's end was given a
  millisecond, the read that answers kept work included: FHIR `$decide` answered `503
  PartlyDone` for a decision it had recorded (of sixteen read-backs at once, ten times, 120 of
  160 were refused in the re-check's run and 138 to 142 in this one's; none now). A read-back's
  first try has the record's 2 s now (points 3 and 8). Of the same kind: a job's slice cut at the
  drain's end gave its claim back with a millisecond's bounds, and behind another writer it
  failed quietly, so the slice waited out its claim's two minutes; the release is a last step
  now, with 2 s at the least, and another instance takes the slice at once.
- **Where the record said more than the code** (N1 to N6). A job's whole step is what a
  request sent again repeats (point 3), and the API guide names what a `503` with a
  `Retry-After` may have kept. A CDS order hook stopped by a fence says Mendari stopped
  recording decisions, not that it was busy, and the security log says `store.partial` with
  `fenced`. The pool's check of a connection may end half a second past an instant (points 4
  and 8). `mendari eval --db --out` says its report file holds the run the database did not
  keep, and an unrecorded decision or evaluation says its usage was counted only when it was.
  The drain's advice counts the Kubernetes example's `preStop` wait (the drain and 15 s).
- **A cold start whose database stops answering** (A). The whole open had the long read's
  bound, so a cold start whose database froze while it read the schema waited 10 minutes and
  5 s. Its reads of the mark and the catalog have the ordinary bounds now, and what it changes
  the long ones, raised with its first change in that statement's round trip, so the open runs
  no more statements under the lock (8 at most, as before): frozen, a cold start is refused
  within the statement's bound and the client's margin (35 s by default; 1.6 s in the test,
  with a bound of 1 s and a margin of 0.5 s), and a migration whose `ALTER TABLE` waits 1.5 s
  for its table, against a statement bound of 1 s, migrates.
- **A secret shown once** (B). A publisher token's mint read its row back after its write, and
  a site's ticket read itself back: a busy store there answered `PartlyDone`, the write kept and
  the secret never shown. Both answer from their write now (`RETURNING`), as an API key, an
  invitation, an access token and a session's cookie already did. Every place the package makes
  a random value is listed, each secret shown once with the route that answers it, and a test
  holds each such route with every session refused from its write on (a session's cookie, which
  no store call follows, by reading: its tests reach it through an identity provider's flow).
- **A bound that is off** (C). The drain's check counted the bounds that are on, and a wait
  whose bound is off can outlast any drain. `mendari serve` names each such bound at start and
  says that no drain covers it. It does not refuse to start, a drain set or not: off is the lever
  for a bound that proves wrong in production, which a refusal would turn into a server that
  does not start at its next restart, and with Mendari's bound off the database's own holds
  (a role's `lock_timeout`, say), which the server does not read.
- **A store that writes nothing, on FHIR routes** (D), was `not-supported`, which says the
  operation is not supported at all. It is `no-store` now, FHIR R4's code for a persistent store
  that is unavailable (a kind of `transient`). A busy store stays `transient`. A request answered
  `PartlyDone` stays `processing`, which R4 gives what there is no point sending again unchanged:
  `transient` would tell a FHIR client to send it again.
- **Windows** (E) is no server platform of Mendari's: every deployment it documents runs Linux
  (its image, the one-machine install, Kubernetes, Vercel), and CI tests nothing else. The
  operations guide says so where it lists the client's bounds, since there the client could not
  end a wait on a database that stops answering.

**The third re-check.** A fifth engineer checked those fixes, found each closed, and found one
defect more and three places where the record said more than the code. Asked where the line
between the deployment and the agent falls, the lead engineer drew it as point 4 says, by
certainty, and checked each place a call can fail against it. Each was fixed test first:

- **A call that waited for a connection of Mendari's own** (F1). The pools of outbound
  connections held 64 and 32, an evaluation asks eight cases at once, and a call that waited
  for a connection past its timeout failed as the agent's `timeout`: the run was kept. Each pool
  now holds a connection for every call the slots admit, a call finds one or fails at once, the
  deployment's, and its own time begins once it has one: a call that waited 0.8 s had 0.2 s of
  its 1 s left and failed, its service answering in 0.6 s, and is answered now.
- **Whose failure it is** (the design question). An `llm` variant's model provider refusing the
  deployment's key, credit or rate is the deployment's, and so are a host short of what a
  connection needs, the deployment's egress proxy and outbound settings, and a sealed token its
  keys cannot open. A first fix made every refusal of a service called with the deployment's
  `MENDARI_AGENT_TOKEN` the deployment's; the lead engineer showed that such a service could
  then void the runs it does badly in by refusing them, and every answer of the agent's own
  service is the agent's again, whatever its status. A test holds every exception httpx raises
  and every status to the rule, and each refusal of Mendari's own through both clients.
- **A name's lookup** (the lead engineer's). Its wait was the resolver's: 10 s in the release
  image, past the call's timeout. It is held to the call's time now, one lookup a name, and
  capped at as many names as calls may be made; the cap's refusal first escaped as a raw error
  through the console's client and the address's check, and now meets the rule as the others do.
- **Where the record said more than the code** (F2, n1, n2, n4). The changelog and the PHI guide
  listed a store that writes nothing among the `503`s with a `Retry-After`; it has none. `mendari
  eval --out` to something that is not a file said its ledger was beside it. The margin past the
  drain was five seconds where its own arithmetic is six (point 8). A slice's failure written
  past the drain had a millisecond's bounds; it is a last step now, as its claim's release is.
- **Tests that held only on a quiet machine.** Four tests failed under load, and a sweep of the
  suite under a synthetic load (sixty processes spinning on ten cores) found others: each now
  measures what it proves as load leaves it (a decision thread's CPU, not the wall clock; a try
  counted where it begins), each passing alone and under the load.

**The fourth re-check.** A sixth engineer checked those fixes while they were being finished,
and found places where the rule's own lists did not hold. Each was fixed test first:

- **An address this host cannot route to** (R4-1). Linux gives `EADDRNOTAVAIL` for a connect to
  any IPv6 address where IPv6 is switched off (`net.ipv6.conf.all.disable_ipv6=1`, a hardened
  host's setting), and the resolver gives a name's AAAA record after its A record. Each address
  was tried in turn and the last one's failure raised, read as no local port left: a service
  with both records that refused one connection at its IPv4 address voided its own run (in the
  release image, a run cut where the commit before kept 32 `provider_unavailable`; kept again
  now). `EADDRNOTAVAIL` is the agent's, a later address's failure never stands for an earlier
  one's verdict, and a call is the host's only where every address failed for a reason of the
  host's own. Beside each errno left, the code says why no choice of a service's can lead the
  host to give it.
- **A proxy's verdict on a destination** (R4-2). An egress proxy's answer to a tunnel is its
  verdict on where the call was going: one that guards against server-side request forgery
  (stock Squid) refuses a name that resolves to loopback or a link-local address with `403`, and
  a guard such as Smokescreen answers a destination it denies with `407`. A service could void
  its run by pointing its name there. Every answer of a proxy to the tunnel is the agent's now,
  as a `502` is; the deployment's is what fails before the destination is named, the proxy out
  of reach.
- **The lookups, shared** (R4-4). One table held every organization's lookups, and setting an
  address began one with no slot and no rate limit: an administrator who set addresses their own
  DNS does not answer for filled it, and every other organization's call that needed a lookup
  was cut. Setting an address looks its name up apart now, and a lookup nobody waits on no
  longer counts against the names calls may begin.
- **Errors that escaped** (R4-5 to R4-7). A host the resolver cannot encode killed the lookup's
  thread and met an `assert`; an address httpx cannot build (a malformed punycode label, a port
  that is not a number) raised its own error out of a provider; the public client was built
  outside the guard the deployment's client is built under. Each is placed now: a name that is
  not one and an address no request can be made to are the agent's (`invalid_endpoint` where it
  is set), outbound settings that build no client the deployment's.
- **Cookies** (R4-8, older than the wave). Each shared client kept the cookies an answer set and
  sent them back: one organization's session at a service rode on another's call. Neither keeps
  one now.
- **A slow store counted as the service's time** (R4-9). A wait of Mendari's own before a call
  that did not run out was spent from the decision's deadline: with the budget's count taking
  2.5 s against a deadline of 2 s, the calm agent's service was asked nothing, its 12 automated
  cases and 4 urgent misses were saved as 0 and 0 with 36 `timeout`, and the run was kept. In a
  run the deadline counts the agent's side only now (point 4): the service is asked its 24 calls
  and the report is the agent's own. A live decision and a connection's check keep one clock.
- **A rate limit a run could have waited out** (R4-3). An account that admitted 6, or 11, of an
  evaluation's 12 calls a window finished none of five tries, by the route, by one worker or as
  a job, and was billed 30 and 55 calls for nothing kept. A run waits its account out now, in
  turn, under bounds of its own (point 4): each road finishes at 1 call a window as at 11, with
  12 calls billed. The turns are needed and not a refinement: with each call waiting on its own,
  the calls that wake at a window's opening race for it, and one whose thread reaches the
  account after the others loses every window, until its waits pass their bound and the run is
  cut for one thread having been slow (a test shows it with real threads, and that in turn the
  same call is answered).
- **Found while fixing the two.** A report kept after its run waited read the account's pace as
  the agent's latency: a case's latency in a run counts the agent's side only. Every other
  figure made of an agent's answers kept what it had when the deployment stopped a call, and is
  a run now, by one rule over the package (point 4): among them the judge of a written
  evaluation, whose missing grades were held to be only stricter, and are not (on 102 outputs
  both graded, a judge that passed ten the clinicians failed is withheld; with four of those ten
  not graded it is validated, and its pass share published). And the turns had a gap: a call
  that looked for a turn to take just before the account turned another call away found none,
  then found the account closed, waited its time out on its own, and was sent at the opening
  beside the call that held the turn, where one of the two lost the window. A call looks for
  its turn again before each step of that wait now.

**The fifth re-check.** A seventh engineer read the waits themselves, found the fourth
re-check's findings closed, and found six defects and seven nits around them. Each was fixed
test first:

- **A job that could never be finished** (R5-1, a regression of the fix before). A job keeps a
  slice's cases and writes its report in two transactions. Where the second met a busy store
  the job was left running with every case kept and no report, and every later call asked a
  slice that had decided nothing for the report's question order: a `500`, for good, the cases
  paid for and never reported. The order is the job's own agent's now, a job with every case
  kept goes straight to its report, and a job whose agent is gone by then is failed with the
  reason, never left running. One rule holds the family: whichever session an `advance` opens
  is refused by a busy store (once, twice running, or with every session after it until the
  call ends), the job advanced again ends in the report a job nothing refused writes, byte for
  byte, written once.
- **A quota's alert inside a call's deadline** (R5-2, the family of R4-9). The count was a block
  of Mendari's own and the alert a reached quota sends (a webhook's round trip and a record)
  came after it, inside the deadline of the call that reached the quota: with a webhook that
  said nothing, that call was cut as the agent's `timeout` in a run that was kept. The block is
  around the budget's whole hook now, and a rule over the package holds every place a provider
  calls it.
- **The waits' steps in a bounded agent's second** (R5-3). Point 4 says what was done, and what
  is left: the collector's share, and the pace of a thread that has just slept.
- **A job at its account's limit spent counts on calls never answered** (R5-4): two a window,
  against the day's budget and its organization's quota. At one call a minute a job of 12
  calls spent 34 counts, and a quota sized to the job's own calls ended it with 4 of 12 cases
  kept. At five calls a minute, the re-check's own setting, it spent 16, and such a quota
  ended it with 5 of 12. Both halves are gone: the count of the call a slice gave up is given
  back, and a slice that kept cases says when to advance the job again, so no second slice is
  turned away for nothing.
- **A dialog that started a job over** (R5-5). The Agents view's "Evaluate" dialog made a new
  job each time it was pressed, so after a refusal the job says to advance from, pressing its
  one action paid for every kept case again. It keeps the job it made, and its action reads
  "Advance again".
- **A test that lost a race under load** (R5-6): a server frozen by a timer, before the
  statement it was to interrupt. It freezes as the statement's own bytes pass.
- **The nits.** A refusal reads as one from its first sentence to its last, whatever its work
  (the words that stand for the work come from one table, wherever the refusal is put
  together), and a job's slice speaks the job's words: what the job keeps, and that it is
  advanced again. A request that is several runs has one patience for its model account. Each
  record of a calibration's fit is a case of its own. And ten parts of the wave that no test
  held are each held by one. The round then read its own changes the same way, line by line,
  and took out 15 parts its proof had not named: eight more were held by no test, and each is
  held by one now (99 parts in all, each caught when taken out).

**The sixth re-check.** An eighth engineer found every finding of the fifth closed as it was
reported, three of their families holding under attacks of their own, and one family left
open, with six nits. Each was fixed test first:

- **A job's slice another call holds** (R6-1, the family of R5-5). A call that asks for a job
  while another call has its slice was answered the job as it is and nothing else, so the
  console's loops sent their next advance at once. With the agent store's rate limit on (240
  writes an hour, 60 at once) the Evaluate dialog spent a person's whole allowance in under a
  second, on a slice that would have ended by itself; with it off it spent its 2,000 advances,
  said the evaluation had stopped, forgot a job that was still running, and made another on its
  next press, which paid for every case again. Three things changed. The server says the slice
  is held, beside the job's progress, with the seconds to wait before asking again: 15, the time
  that limit takes to give one write back, so that waiting costs a caller nothing of its
  allowance however long the slice is held (a deployment that admits fewer writes an hour is
  told its own interval; none is told less than 15 s). The console waits them out, the dialog
  and the job's own button alike, for as long as one call can hold a slice (250 s then:
  seventeen waits of 15 s, 255 s in all; the seventh re-check made it the claim's own end,
  below), and then gives the job back to the person in the job's own words. And the dialog
  forgets a job only once it has ended failed: one still running when its loop is spent is
  kept, and its action stays "Advance again".
- **A refused try's CPU in a live decision** (n1). Point 4 said a try the account turned away
  gives its CPU back to a bounded agent's second in a run and in a live decision alike; the
  code read the CPU clock only for a run's call. The code was brought to the words: only the
  agent's own work counts in its second.
- **A busy store met after cases were kept** (n4). A job's call that kept cases, or wrote the
  report, and then met a busy store was told "Nothing was changed". Such a call answers from its
  own write now (the save of a slice's cases, the report's), so no read stands between kept work
  and its answer. And a busy store met once a call has the job's step (a slice it claimed, or
  the report of a job whose every case is kept) is refused in the job's own words: what the job
  keeps, and what advancing it again does (it goes on from its cases, it writes its report, or,
  its agent gone, it is ended). "Nothing was changed" is said only where the claim itself was
  refused. One rule holds the family: every session a job's calls open is refused in turn (once,
  twice running, or for the rest of the call), and no call that changed anything of the job's
  row is told that nothing was changed.
- **The record and the proof.** A run its account's limit cut has counted a call for each of
  its workers, not one (n2), and this record's figure for R5-4 joined two settings (n3): both
  are as measured now, above and below. A pace kept a figure nothing read (n5): it is gone,
  and a rule holds each figure a pace keeps to a reader. And the check that keeps calls which
  reach a job's report together from each writing one was held by no test (n6): it is held by
  two, on both databases.

**The seventh re-check.** A ninth engineer found every finding of the sixth closed as it was
reported, R6-1's family holding in Chromium against the real server for everything the brief
named, one cost that the sixth's fix turned from a chance into the expected outcome of its own
scenario, and four nits. Each was fixed test first:

- **A live slice past its claim** (R7-1). A slice's claim held its job for two minutes, renewed
  only for a wait part-way through a case, while a slice decides cases for 20 s and then the case
  under way, which may take the deployment's whole deadline (up to 270 s) and Mendari's own
  waits besides, which a run's deadline does not count. A slice alive and well ran past its
  claim, and a second caller (who asks every 15 s since R6-1) took the slice, decided the same
  cases and paid for their calls twice: reproduced scaled (a claim of a second, a call of a
  second and a half, the second caller at 1.1 s), and at the real figures with the claims'
  clock moved (the eighth ask, two minutes after the first look, took the slice). The claim
  covers the slice now, always: a slice has a time of its own, 290 s (`SLICE_REQUEST_S`), the
  platform's limit on a request less 10 s, which its claim covers, never renewed, and every
  wait of the slice ends inside it (point 4). The longest one call holds a job is that one
  figure: the console takes it from the server (`held_s`, the end of the claim it found) and
  keeps no figure of its own, and a test holds that nothing restates it.
- **"This one did nothing"** (n1), said of a call whose own slice had lost the job to another
  call, having decided cases whose calls were paid for and counted. Such a call says what it
  did now (`lost`: the cases it decided and could not keep, their calls counted, and paid for
  again as the job goes on), and who holds the slice until when, or that it is free; "did
  nothing" is said only where a call's first look found the slice held.
- **"At the latest", rounded down** (n2). A time named to a person was rounded to the nearest
  minute from two minutes on: a claim of 149 s or 150 s "ended in 2 min at the latest", and the
  130 s a slice waits part-way through a case read "no more than 2 min in all". Every such time
  is said as it is, to the second, rounded up (`errors.span`), held over every word a job and a
  run say at 119, 121, 149, 150 and 250 s. The other times the package names to a person (a rate
  limit's `Retry-After`, the seconds to midnight) were rounded up already.
- **The console's waits outlived the person's view** (n3). The job's own button went on asking
  after its view was left, while it waited for a held slice or for the account's limit, and
  ran the job with nobody there. The console asks for a job only while the person is still
  there: the button while its view is shown, the Evaluate dialog while it is open, and closing
  the dialog while it waits (Cancel, Escape, leaving the view) is how its waits are cancelled.
  The tests found one more door of it: a dialog asked once more where its wait ended between
  its closing and its taking out of the page, so it asks whether it is open, which closing it
  changes at once.
- **A rule that held a figure by its name** (n4). The rule that each figure a pace keeps is read
  counted a read of the figure's name on any object, and seven of the thirteen names are read on
  others: it counts a read only on the object that keeps the figure now, and a second test holds
  every name the package binds a pace to. With the one read of `Pace.answered`, or of
  `Pace.began`, taken out, it fails.
- **The benchmark's baseline** held a decision to 30 round trips, where the code takes 29 since
  a gain older than the round: taken again, so that a return to 30 fails.

**The eighth re-check.** A tenth engineer found every finding of the seventh closed as it was
reported, and two ways a slice was cut and its cases paid for twice, both closed by one rule:

- **A case begun at the edge of a slice's time** (R8-1). A slice began a case where the case's
  agent's whole deadline and the slice's last steps still fit, with nothing for the case's own
  waits on the database; at a long deadline (above about 261 s) the case begun last had what its
  start left, down to a millisecond, for its first call's count, and another count holding the
  day's row (every model call of the deployment counts on it) for 20 ms cut the slice as a busy
  store's: "the database was busy", every case it had decided thrown away and, the console
  sending the `503` again, paid for again. A case begins now only with a first try of a wait for
  its own first waits (2.5 s), a wait for the account leaves that room after it, and so does a
  quota's alert; and a wait whose bound was the slice's time, not the store's own, which runs
  out, is that time's (`OutOfTime`): never a busy store's, it ends the slice at the case under
  way, with a wait to ask again at its first call and `JobCaseUnfinished` part-way through.
- **A slice the deployment cut** (R8-2, older than the round). A store busy past its own bound,
  a stop's drain, connections all in use, a host short of resources: each cut kept none of the
  slice's cases, though their figures were the agent's own, with a `503` and a `Retry-After`
  that the console sent again by itself, the next slice paying for those cases again. Point 4's
  "it never pays for the same calls again unasked" did not hold. A slice now never throws away a
  case it decided whole, whatever ended it (point 4), and an answer that would pay again if sent
  again carries no `Retry-After`. One test holds it over every way a slice can end early,
  through the route on both databases and in Chromium against the real server; a way not in the
  re-check's list was found by it (a stop whose drain the case under way ends inside: that case
  is kept, its calls answered before anything was cut).
- **The job's button stopped on a repaint of its own view** (N8-1): choosing another agent in the
  header paints the Agent store again, and the button's check was the element of the paint that
  showed it. It asks while the route shows the Results tab now, and a repaint shows the job it
  runs as running, so no second loop starts.
- **The benchmark held every figure to the widest spread of any** (N8-2): one caller at 1 ms
  spreads a fifth, so the eight-caller figures, which measure the chain's lock and whose runs
  agree within a few percent, could fall a fifth and pass (two fifths in CI). Each figure is held
  to its own runs' spread now, one that is not steady is reported only, a check measures the
  median of three runs, and CI holds a runner to a runner's own baseline ("Left as they are"
  says what each lets pass).
- **A test read noise as a give-back** (N8-3): the CPU of a try a provider's own overload
  refused was measured as the difference of two decisions, with no room below, and a millisecond
  more in the first failed it. It is measured inside the decision, around the try, and holds
  against a millisecond of noise outside it; no other test of the suite holds a CPU or time
  figure as the difference of two runs with an exact bound.

**The ninth re-check.** An eleventh engineer found every finding and nit of the eighth closed as
reported, 0 High, 0 Medium, one Low of the paid-again family for two callers, and two nits:

- **A held console's own ask paid again for a case another slice dropped part-way** (R9-1, older
  than the eleventh round in its first cause). With two callers on one job (two windows, a
  colleague, or a second press after a lost response), the second was answered `held` (15 s) while
  the first slice ran. When the first slice then dropped a case with paid calls, it kept no word
  of the drop with the job, so the second caller's automatic 15 s follow-up claimed the next slice
  and paid for that case's calls again without showing the refusal words or any press after the
  cut. Now, whenever a slice drops a case with paid calls (or a save cannot complete after paid
  calls), it atomically writes a pause marker (`claim = "paused:" + canonical_json(...)`,
  `claimed_until = NULL`, keeping `mendari-engine/2` with no schema change) in the exact same
  transaction that clears `claimed_until` (`_keep` or `_release`, only if it still owns its
  claim). Every paid-drop refusal carries `"paid_again": true` and no `Retry-After`, and every
  subsequent advance without `{"pay_again": true}` (strictly validated on
  `POST /api/store/jobs/{job_id}/advance`) is refused with the stored refusal (`JobPaused`: exact
  status, error code, words, `"paid_again": true`, no `Retry-After`, no duplicate
  `eval.unrecorded` log line) without claiming or deciding anything. The console (`ui.js`,
  `store.js`, `agents.js`) sends `{"pay_again": true}` ONLY on the very first POST of an explicit
  user click made after that view or dialog showed a `paid_again` refusal for that job — never on
  any automatic retry (`held`, `limit`, `time`, or `503 Retry-After` via `answered()`) or
  subsequent slice, and never persisted across reloads or windows.
- **The changelog's 0.2.2 dependency lines** (N9-1): corrected to state that cryptography 51.0.1
  is built with OpenSSL 4.1.1 (as 51.0.0 is) without 51.0.0's two Fernet regressions, OpenSSL
  4.0.3 fixed fourteen CVEs (the advisory of 29 September 2026), and tzdata 2026.6 is in the lock
  while the dependency floor stays `tzdata>=2026.4`.
- **Where the slice's own time ends a case's database wait** (N9-2): the record previously said
  that happened only at a long deadline in the last case begun, and that at the default 120 s
  deadline the store's own bounds ended every wait first. Because `fits` admits waits for the
  model account part-way through a case down to `WAIT_ROOM_S` (2.5 s), a case's later database
  waits have what is left of the slice — down to 2.5 s at any deadline from about 129 s for a
  lock wait (5 s), and down to about 12 s even at the default 120 s for a connection or statement
  wait (30 s), in any case including the slice's first. Updated in point 4, "Left as they are",
  the incident runbook (`eval.unrecorded` `time`), `docs/deploying-with-phi.md`, and
  `JobCaseUnfinished`'s `time` wording (`errors.py`).

Left as they are:

- A database wait already under way at a stop keeps its bound (a free connection's or a
  statement's, 30 s; a lock's, 5 s), which the drain covers: `mendari serve` counts it. A
  statement under way on a database that stops answering altogether is ended 5 s past its bound,
  which a stop may cut.
- A `COMMIT` cut by the watchdog is a `500` whose outcome is unknown, and is not tried again:
  until wave E4, a caller's retry could repeat the work.
- A deployment whose egress proxy turns its calls away (its credentials wrong, the agent's
  service not on its list) has every call of an evaluation fail, as the agent's: the report
  shows it whole and plainly broken, no case answered, nothing automated.
- A platform that ends a request ends an evaluation's with nothing saved and what was billed
  unwritten, as before this record (Vercel ends a function at 300 s). The route's own time is
  its cases over eight, each up to the decision's deadline, and one that met its account's limit
  asks one call at a time for a minute after each refusal and waits up to 130 s: no bound of
  Mendari's holds the whole under a platform's. A long evaluation is run as a job, a slice a
  request, or by `mendari eval`.
- A job at its account's limit costs one refused call a window more than the account's pace
  needs, unbilled and counted against nothing: the call by which a slice learns that its
  account is closed. A caller that advances the job before the time it was told costs itself
  one more each time. A store too busy to take the count of such a call back (two seconds are
  tried) leaves it spent.
- The quota's alert is said when the call that reaches the quota is counted. Where that call's
  count is given back (a job at its account's limit, at the quota's last call) and the quota is
  reached again when the job makes the call, it is said again: twice in a day as the console
  advances the job, a window apart, and once more for each advance a caller sends before the
  time it was told, whose call is turned away, and its count given back, in the same way.
- A run its account's limit cut (the evaluation route past its 130 s, a command at a limit
  counted by the hour) has counted, beside the calls it made, the call each of its workers
  gave up: a worker counts its call before it waits for the account's turn, so one for each
  worker at the most, unbilled (eight on the evaluation route; with eight workers a command
  counted five in one run and eight in another, with one worker one). Nothing of such a run
  is kept, so nothing gives those counts back; a job gives its one back because it goes on.
- A slice killed (its function ended, its process gone) holds its job for its claim, which
  covers the slice's whole time from its first look: up to 290 s (`SLICE_REQUEST_S`) before
  another call may take the slice, where the claim of 120 s held it that long, and up to 130 s
  more for a slice that had waited part-way through a case. A stop gives the claim back as a
  last step, as before.
- A slice's own time is measured from its call's first look at the job. What the request did
  before (sign-in, its rate limit, its slot, the route's read of the job) is outside it, in the
  10 s the platform's limit keeps besides: on a store so slow there that it takes longer, the
  platform may end the slice before its own time, its claim then running out at its end, as it
  ends any request, with what its calls used unwritten.
- Each wait of a slice ends inside its time. Every case begins with a first try of a wait
  (2.5 s) for its own waits on the database, which an ordinary store answers in milliseconds;
  without waits for the model account, cases at the default 120 s deadline begin with over two
  minutes for their own waits. Where a case begins at a long deadline, or once any case (the
  slice's first included) has waited for its model account part-way through, its later waits on
  the database have what is left of the slice, down to `WAIT_ROOM_S` (2.5 s) — at any deadline
  from about 129 s for a lock wait (5 s), and even at the default 120 s (about 12 s left at
  least) for a connection or statement wait (30 s). A store slower than what that case has left
  ends a wait by the slice's time (`OutOfTime`), not a busy store, and the slice ends at that
  case, keeping every case before it. At the case's first call nothing of it is paid for, and
  the slice ends with a wait to ask again (`short_s`); part-way through, the case's calls are
  paid for again only when a person explicitly confirms (`JobCaseUnfinished`, `time`, with no
  `Retry-After` and `"paid_again": true`). The work between the slice's waits (its rules, its policy, its ledger)
  is not waited and not bounded: the room its last steps keep has a second for it, which a
  machine loaded past running it may not keep. Before its first case, a slice's reads have its
  whole time less its last steps: its time could end one only once the store had kept the slice
  waiting for over four and a half minutes, which is a busy store's, and said as one.
- A slice ended early keeps the cases it decided whole and drops the case it was deciding, whose
  calls, where it had any paid for, the job pays for again when a person advances it. A stop drops
  the case under way at the signal unless its decision returned before the drain ended, and a case
  whose decision returned after (its call perhaps cut at the drain's end) is dropped, with every
  call it made; a stop that came once the slice had decided every case the job had left, each whole,
  cut nothing, and the slice writes the job's report. A save that cannot complete (the database busy
  until the slice's claim ends) keeps none of the slice's cases, and where they had calls paid for,
  the job pays for them again when a person advances it.
- With a long decision deadline a slice has little of its time left to start cases in and none
  to wait for its account part-way through a case (at 270 s: cases begun in its first 9 s, and
  no such wait): a job of quick cases takes more slices, and one at its account's limit stops
  at a case it had paid calls for, where a shorter deadline would wait (the refusal says so,
  `time`). A slice whose first reads left it no time for one case starts none and says so.
- The alert a reached quota posts from a job's slice is waited for no longer than the slice's
  time leaves less a first try of a wait; its post goes on, on a thread of its own, and is
  recorded when it ends. A process that ends before then loses it unrecorded, as one that ended
  during the post did.
- A call that finds a job's slice held is told to ask again in 15 s whatever is left of the
  other call's claim (its words and `held_s` say how long that is at the most): a slice free a
  second later is taken up to 15 s after it was free. The console asks until its waits pass the
  end of the claim it first found (290 s (`SLICE_REQUEST_S`) at the most), and then shows the
  job's words and stops: where a colleague's console is advancing the same job, slice after
  slice, the job goes on there, and the person advances it again here when they choose. If the
  running slice drops a case with paid calls (or cannot save paid cases), the job atomically
  records a pause marker so the held console's 15 s follow-up (`{}`) is refused with the drop's
  words and stops, paying nothing until a person explicitly clicks again to confirm
  `{"pay_again": true}`. Each such ask is one write of the agent store, which the limit has
  given back by the next. One
  person who advances a job from two windows has both draw on one allowance: while the second
  waits (until that claim's end, for each press), its asks take what the limit gives back, and
  the first's advances, one a slice, come from the 60 at once. A deployment that admits fewer
  than 52 such writes an hour is told a wait the console does not make (over 70 s): it shows the
  job's words at once.
- The console asks for a job only while the person is still there: the job's own button while
  its view is shown (the route says the Agent store's Results tab, whatever paint of it is in
  the page), the Evaluate dialog while it is open. Leaving the view, or closing the dialog while
  its job waits (which is how its waits are cancelled), stops the asks; the job keeps everything
  it kept, and is advanced again from it. A dialog closed and opened again makes a new job, as
  before: the first stays under Results with its own button.
- The benchmark holds decisions a second where the database is 1 or 5 ms away, each figure to
  its own runs' spread in its baseline (at least 5%), and reports only a figure whose runs spread
  wider than 15%; a check measures the median of three runs, and round trips are held exactly
  everywhere (`tests/baselines/README.md`). On this machine's baseline (five runs taken apart):
  the eight-caller figures at 1 ms fall 5% (through PgBouncer) to 7% (two processes, straight)
  and pass, at 5 ms 7%, and one caller at 5 ms 10% (straight) and 11% (PgBouncer); one caller at
  1 ms (its runs 22% and 24% apart) is reported only. In CI, on a runner of four processors, a
  runner's own baseline (nine of the job's measurements of this branch, merged): at 5 ms every
  figure falls 13% and passes, the widest spread of a day's twenty CI measurements, since runners
  differ from one another more than nine runs show; at 1 ms none is held (its runs 17% to 28%
  apart, up to 55% over the twenty). A fall smaller than those passes; a change that holds the
  chain's lock longer is caught at 1 ms on this machine, and at 5 ms in CI only past 13%.
- A garbage collection that falls on the deciding thread of a bounded agent's decision is
  counted in its second for its patterns (point 4): a decision for after 0.2.2.
- So is the pace of a thread that has just slept (point 4): what follows a wait takes the
  thread up to 6 ms more of its CPU than the same work otherwise (seven waits of 65 s: 0.2 to
  6.5 ms), and what follows a model's own answer of 20 s up to 4 ms. The fifth re-check's own
  trial of R5-3 holds a real wait of 20 s to one millisecond of the second against a model that
  answers at once, so it passes or fails with the machine: 3.3, 0.1, 1.8, 1.6, 1.2 and 1.3 ms
  in six runs after the fix, at loads of 26 down to 4, under a third of a millisecond of each
  the wait's own steps, where it was 9.4 ms before. The suite's test spends the CPU on purpose,
  on a clock of its own, and does not sleep.
- While a run waits at its account's limit, live decisions on the same key are turned away
  ("What it costs"). Nothing but asking in turn leaves them room.
- A hang seen once in four local Postgres runs was not reproduced in nine whole runs since,
  eight of them with every thread set to be dumped once a test passed 300 s: none did. Three ran
  on a test container started without the settings CI gives it (14, 18 and 44 minutes,
  checkpoints up to 429 s; the first such container logged 509 and 639 s), six with them (9 to
  28 minutes, at the machine's load up to 139; their longest checkpoints, 67 to 273 s, are
  writes Postgres spreads over its interval on purpose, with their sync at milliseconds).
  What was seen fits a container that syncs to disk: there a commit waits for its log's `fsync`,
  and a checkpoint that cannot keep up holds every commit for minutes. CI's container does not
  sync, and no run on one like it stopped. Not proven: the hang itself was never caught.

The numbers after the fixes: a decision's round trips 29, and 10 under the chain's lock, as
before them; the lock's ratchet over 100 sites, two of them new (a job's slice keeping its
usage, 3, and giving back its claim, 1); decisions a second within 5.0% below and 1.7% above the
branch before them; the demo agent at 326 of 600 automated. After the re-check's fixes, the same
on the whole suite on Postgres (9,335 passed): a decision's round trips 29, every scenario's
as its baseline, straight and through PgBouncer; the ratchet's 100 sites as before, an upload's
finish at two statements under the chain's lock where it ran four; decisions a second holding
to the benchmark's baseline (the database 1 ms away: 17.0, 58.2 and 58.6 a second straight,
15.8, 56.1 and 56.2 through PgBouncer; 5 ms away: 5.2, 14.5 and 14.7, and 5.2, 14.3 and 14.5);
the demo agent at 326 of 600 automated. Recording what a request committed adds no round trip:
it reads the server's own answers. After the second re-check's fixes, on the same machine: the
whole suite on Postgres (9,362 passed), the lock's ratchet holding over its 100 sites (a store's
open at 8 statements under the lock, as before: the raise of its bounds rides with its first
change); a decision's round trips 29, and 10 under the chain's lock, every scenario's as its
baseline, straight and through PgBouncer; decisions a second holding to the benchmark's
baseline (the database 1 ms away: 17.0, 55.5 and 57.6 a second straight, 16.6, 54.0 and 54.9
through PgBouncer; 5 ms away: 5.4, 15.1 and 15.4, and 5.3, 14.7 and 14.9); the demo agent at 326
of 600 automated. A secret's answer from its write (`RETURNING`) adds no statement: it drops the
read that followed. After the fourth re-check's fixes, on the same machine: the whole suite on
Postgres as CI runs it (9,663 passed) and on SQLite (8,279 passed), each beside the other at
the machine's load up to 135; the lock's ratchet holding over 102 sites, two more than before (a
job written failed, 2 statements under the lock, and a slice's claim renewed before a wait, 1);
a decision's round trips 29, and 10 under the chain's lock, every scenario's as its baseline,
straight and through PgBouncer; decisions a second holding to the benchmark's baseline in three
runs at a quiet moment (the database 1 ms away: 17.0, 56.9 and 56.8 a second straight, 17.8,
54.7 and 54.4 through PgBouncer; 5 ms away: 5.3, 14.9 and 15.1, and 5.3, 14.7 and 14.8), and
straight to Postgres within 2.0% below and 1.7% above the commit before these fixes, the two
measured one after the other; the demo agent at 326 of 600 automated. A run's waiting adds
nothing to a live decision but two reads of the time that was Mendari's own, which its latency
leaves out. After the fifth re-check's fixes, on the same machine: the whole suite on Postgres
as CI runs it (9,763 passed) and on SQLite (8,345 passed), one after the other, the machine's
load 22 falling to 6; the lock's ratchet holding over its 102 sites, none new and none with a
statement more (a count is given back in a transaction of its own, outside the chain's lock, and
the report's step of a job reads in a session that is not exclusive); a decision's round trips
29, and 10 under the chain's lock, every scenario's as its baseline, straight and through
PgBouncer; decisions a second holding to the benchmark's baseline in one run at a quiet moment
(the database 1 ms away: 16.8, 56.7 and 56.0 a second straight, 20.5, 56.2 and 55.7 through
PgBouncer; 5 ms away: 5.3, 15.0 and 15.1, and 5.2, 15.3 and 15.7); the demo agent at 326 of 600
automated. For an agent the deployment owns, a block of Mendari's own looks once for a budget
and reads no clock; point 4 says what a wait leaves of a bounded agent's second. After the sixth
re-check's fixes, on the same machine and on Postgres 16.16 (`main`'s move from 16.15, merged
first): the whole suite on Postgres as CI runs it (9,841 passed) and on SQLite (8,389 passed),
one after the other, the machine's load 20 falling to 4; the lock's ratchet holding over its 102
sites, none new and none with a statement more (a call that finds a job's slice held answers
from the look that found it, and a job's call answers from its own write: a session fewer for a
slice that kept cases, and for the report); a decision's round trips 29, and 10 under the
chain's lock, every scenario's as its baseline, straight and through PgBouncer; decisions a
second holding to the benchmark's baseline in one run at a load of 8 falling to 5 (the database
1 ms away: 20.9, 57.0 and 57.4 a second straight, 16.4, 55.3 and 56.3 through PgBouncer; 5 ms
away: 5.9, 15.7 and 15.9, and 5.5, 15.1 and 15.7); the demo agent at 326 of 600 automated. A
live decision's call on the deployment's own account reads the deciding thread's CPU clock once
a try, as a run's does. After the seventh re-check's fixes, on the same machine: the whole suite
on Postgres as CI runs it (9,910 passed) and on SQLite (8,441 passed), one after the other, the
machine's load 4 rising to 8 and falling to 2; the lock's ratchet holding over 101 sites, one
fewer than before (a slice's claim is no longer renewed before a wait, so the site that wrote it
is gone) and none with a statement more; a decision's round trips 29, and 10 under the chain's
lock, every scenario's as its baseline, straight and through PgBouncer; the benchmark's baseline
taken again to hold a decision to the 29 round trips it takes, where it held it to 30: five
runs taken apart over 26 minutes and merged, at a load of 2 to 7, since five in one sitting had
a spread of 1% that the next sitting's run did not meet with one caller (the database 1 ms
away: 20.1, 57.9 and 58.4 a second straight, 18.2, 56.2 and 56.9 through PgBouncer; 5 ms away:
5.6, 15.9 and 16.0, and 5.4, 15.1 and 14.9; its tolerance, the runs' spread, 0.24); the demo
agent at 326 of 600 automated. A slice's claim that covers its time adds no statement and no
round trip: it takes away the write that renewed the claim before a wait. After the eighth
re-check's fixes, on the same machine: the whole suite on Postgres as CI runs it (9,990 passed)
and on SQLite (8,487 passed), one after the other, the machine's load 9 rising to 27 and falling
to 6 (another engineer's suite beside them); the lock's ratchet holding over its 101 sites, none
new and none with a statement more (a slice ended early saves the cases it decided whole in the
save any slice makes); a decision's round trips 29, and 10 under the chain's lock, every
scenario's as its baseline, straight and through PgBouncer; decisions a second holding to the
benchmark's baseline, each figure to its own tolerance, in a check of three runs at a load of 3
rising to 4 and, at the third run's end, 18 (another engineer's work began, and the median held):
the database 1 ms away 17.6, 57.2 and 58.3 a second straight, 16.9, 55.0 and 56.5 through
PgBouncer; 5 ms away 5.9, 15.9 and 15.2, and 5.4, 14.9 and 14.9; the demo agent at 326 of 600
automated. Telling the slice's own time from a busy store reads no clock more: which bound binds
a wait is known as the wait begins.

## Not decided here

- **Fewer round trips under the lock.** Wave E3. This record bounds the wait and does not
  shorten the hold.
- **Idempotency.** Wave E4.
- **`repeat` and `check` asking at once, and a breaker for each upstream.** The review
  showed that both change decisions: runs asked at once all answer inside a deadline that
  runs asked in series overrun, and an open breaker fails calls that might have succeeded.
  They are changes to be measured on a live upstream, with the instruments of wave E2, in a
  record of their own.
- **Asynchronous I/O.** Not planned: to be measured again after wave E3.

## Alternatives considered

- **Bound the exclusive sessions only** (the first draft). The counters a decision writes
  run outside them, and one stalled writer on a budget's row took every connection.
- **Set the bounds on the connection.** A pooler in transaction mode does not keep a
  session's settings, and refuses them at start.
- **One writing connection.** It keeps all but one writer out of the database's queue, and
  costs a quarter of the rate of writes.
- **One pool, with a share kept back for reads.** It needs a count of who is writing in the
  process as well as the pool's own.
- **Queue a decision beyond the bound for a short time.** It trades a refusal the caller
  sees for latency the caller cannot tell from a slow model.
- **Answer liveness from `/api/health` when the caller sends no credential.** In open mode
  that route does database work for everyone; a route that never does is simpler to keep
  true.
- **Refuse new work with 503 during a stop.** The server already refuses new connections at
  the signal: there is nobody to answer.
- **Keep answering through the drain and say not ready** (a lame duck), so that a balancer
  that asks readiness moves work elsewhere before the listener closes. Kubernetes takes a
  terminating pod out of its Service whatever its readiness says (a terminating endpoint is
  never `ready`), at the moment it signals it, so what it needs is time before the signal,
  which a `preStop` wait gives. And every stop would then last the drain, 30 s: the default
  grace periods (Docker's 10 s, Kubernetes' 30 s) would kill the server while it held work it
  took after the signal, which nothing could log. A connection refused at the signal is the
  one failure every caller can retry safely.
