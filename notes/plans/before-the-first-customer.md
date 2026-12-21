# Before the first customer

On 19 December 2026 the owner put these off until Mendari has its first customer: there is no
customer yet, and no money is spent before there is one. Nothing here is finished, and each
statement of [the engineering standard](../../docs/engineering-standard.md) it belongs to stays
open and says so.

**When to start:** as soon as a first customer or a hospital pilot looks likely. The free items
take about two to three weeks, so do not wait for the contract. **No real patient data goes in
before every item marked "before patient data" is done.**

## Free

| Item | Statement | Before patient data |
|---|---|---|
| Row-level security on every table that holds an organization's data, and the rows the database refuses. A second wall: the application keeps organizations apart today, and tests check it. | 10 | Yes |
| The seven retention changes that need the next writer mark after `/6`, and the items of the data lifetime note still open ([e7-data-lifetime.md](e7-data-lifetime.md)) | 11 | Yes |
| A database fence on the retry writes no chain carries, and the archive check's record under a signed head, at that same mark | 2, 6 | Yes |
| A healthcare lawyer confirms six years for the audit history and signed reports, and the other retention periods | 11 | Yes |
| A busy organization slows another by no more than 20%. It was 14 to 29 times at 32 slots and 4 to 8 times at 12 ([load-diagnostics.md](e3-trials/load-diagnostics.md)). A design review of 19 December 2026 found that two processors cannot give 20% on every run: with turns (`MENDARI_TURNS=1`) and fewer decisions at work, the median might be 1.25 to 1.3 times, and a reliable 20% needs a third processor or a process and database for each organization. | 5 | When two organizations share a deployment |
| A credential that reads the log alone | 6 | No |
| Work that grows faster than the data. Three causes in retention are fixed and measured on the branch `eng/scale-growth` (`283dfb1b`), which still needs a clean review and the whole suite. The registry's fixture build is quadratic, and its fix needs a schema change. | 14 | No |

## Paid, or resting on something paid

Ask the owner with exact prices first. The owner opens every account.

| Item | Statement | Price found on 19 December 2026, before tax |
|---|---|---|
| A key for each organization, wrapped by AWS's key manager | 10 | $1 to $6.50 a month for one organization, about $650 for 100 busy ones |
| Backups and the erasure record on locked AWS storage in a separate account, 30 days for backups and six years for the log; then a restore of a real deployment from it | 6, 9 | $4 to $7.50 a month for backups, $12 to $25 in all for six years of the log |
| The erasure record's custodian on a second machine, required at a site and for production ([e7-erasure-after-restore.md](e7-erasure-after-restore.md)) | 9 | The machine |
| The runs at 1 and 10 million events. The pass marks are approved and fixed; the steps are in [e7-qualifying-run.md](e7-qualifying-run.md) | 14 | $231 expected, $370 at most, for a rented server |

## Already decided, not to be asked again

Keys: AWS's manager, one for each organization. Storage: AWS, locked, in an account of its own.
Retention: the rules in the first table. The erasure record: the 13 defaults of its plan. Only
prices, accounts and the date are open.
