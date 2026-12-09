# Task 3: monthly processing graph (LangGraph)

One command processes one accounting month as a LangGraph `StateGraph`: it collects the documents attached to the
month's e-mails, classifies them with Claude vision, sets duplicates aside, renames and files the documents, records
them in the document index, checks VAT and completeness and builds a package. It stops at two human gates, and
after a gate, Ctrl-C or a failure the same command continues where it stopped.

```bash
uv run python -m foliochain.task3 process --month 2026-11 --workdir <dir> [--demo]
```

This is the **custom workflow** agent type of the assignment (folio's orchestrator rebuilt as a graph); the
**ReAct agent** that answers questions about a processed month is the second agent type, see
[Q&A agent](#qa-agent-react). Its tools are **MCP tools**: every file and index operation goes
through our own MCP server `folio-tools` (FastMCP, `python -m foliochain.task3.server`), which LangChain loads
through `langchain-mcp-adapters` (see [loader.py](loader.py)). The model gets no tools at all: graph code calls the
tools, the model only reads one document and answers JSON.

## The graph

```mermaid
flowchart TD
    START((start)) --> collect
    collect["collect<br/>(collect from e-mail)"] --> classify
    classify["classify<br/>(Claude vision)"] -->|next document| classify
    classify --> unclear_gate
    unclear_gate{{"unclear_gate<br/>(human: classify or exclude)"}} -->|next decision| unclear_gate
    unclear_gate --> detect_duplicates
    detect_duplicates["detect_duplicates"] -->|next duplicate| detect_duplicates
    detect_duplicates --> rename_file
    rename_file["rename_file<br/>(rename / file)"] -->|next document| rename_file
    rename_file --> record_index
    record_index["record_index<br/>(record in index)"] -->|next document| record_index
    record_index --> validate_vat
    validate_vat["validate_vat"] --> completeness
    completeness["completeness<br/>(completeness check)"] --> packaging_gate
    packaging_gate{{"packaging_gate<br/>(human: approve or reject)"}} -->|invalid answer| packaging_gate
    packaging_gate -->|approve| package
    packaging_gate -->|reject| report
    package["package"] --> report
    report["report"] --> END((end))
```

Node names are the constants in [graph.py](graph.py). Nodes that work on documents handle one document per step and
loop back to themselves, so the SQLite checkpointer stores every finished step: a resumed run never sends an
already classified document to the model again and never repeats a finished move.

## folio -> LangGraph

| folio (Claude Code) | foliochain Task 3 |
|---|---|
| `CLAUDE.md` orchestrator | `StateGraph` in [graph.py](graph.py); nodes = steps, state = month, paths, one result per document |
| subagents (`email-processor`, `completeness-checker`, ...) | graph nodes (`collect`, `classify`, `completeness`, ...) |
| skills (`rename-accounting-docs`, `email-processor`, `completeness-checker`) | the node system prompt [prompts/classify-document.md](prompts/classify-document.md), a package resource |
| scripts `tools/*.py` | tools of our MCP server `folio-tools` ([tools.py](tools.py), [server.py](server.py)), loaded through the MCP adapter |
| `filesystem` MCP (sandboxed) | the same sandbox in `folio-tools`: confined to the workdir, no delete tool, no overwriting; the Q&A agent gets only four read-only, month-bound `folio-tools` tools (see [Q&A agent](#qa-agent-react)) |
| Claude vision on PDF/JPG | `document` blocks (PDF) and `image` blocks (JPEG, PNG) in `ChatAnthropic` |
| `_todecide/`, human review | `interrupt()` at `unclear_gate` and `packaging_gate`, with the checkpointer |
| sending e-mail | none: nothing is ever sent |

## Workdir layout

| Area | Path | What is there |
|---|---|---|
| Inputs | `<workdir>/<YYYY-MM>/` | the month's published inputs: `.eml` e-mails (anywhere below, `emails/` in the demo) and `expected-monthly.yaml`. Graph execution never modifies, moves or deletes anything here; `folio-tools` refuses every write into a top-level `YYYY-MM/` folder. |
| Month output | `<workdir>/output/<YYYY-MM>/` | `attachments/<doc id>/<attachment name>` (extracted, one folder per document id), `filed/` (filed documents under their new names), `_todecide/`, `_excluded/`, `_duplicates/`, `package/` (and `package.partial/` while it is built), `reports/` |
| State | `<workdir>/.foliochain/` | `checkpoints.sqlite` (LangGraph checkpointer; it and its SQLite side files must be regular files there, a link is refused before SQLite opens it), `index.sqlite3` (the `folio-tools` document index), `staging/<YYYY-MM>/` (demo preparation), `tmp/` (temporary files of `write_new_file`; one left by a killed process is never read) |

Because inputs and outputs are separate, checkpoints and file moves can never invalidate a prepared month on resume.

**Demo preparation** (`--demo`, only when `<workdir>/<YYYY-MM>/` does not exist): the CLI removes an abandoned
`.foliochain/staging/<YYYY-MM>/` (the only deletion outside `folio-tools`), generates the fictional month of #3
(`foliochain.demo.generate_month`) into that fresh staging folder and publishes it with one atomic rename to
`<workdir>/<YYYY-MM>/`. A published input location is always a complete month; an existing one is used as it is. The
manifest that #3 writes stays in the inputs, but nothing in the graph reads it: every result comes from the e-mails.

Before a fresh run starts, the CLI checks through `folio-tools` (`expected_suppliers`, and `list_folder` with
`hashes` false, which reads names, types and sizes and opens no file, so the manifest is never opened) that the input
folder has a valid `expected-monthly.yaml` and at least one `.eml` file (links are not followed, as in collection).
Otherwise it exits with 2 before collection and changes nothing. `--demo` never fills an existing folder, so the
message names the recovery command: the demo month in a separate working directory next to this one
(`<workdir>-demo`), with the path quoted for PowerShell 7. It keeps the existing folder as it is, and repeating it is
harmless (it resumes, or prints the latest report of a finished month):

```powershell
pwsh scripts/Invoke-Foliochain.ps1 uv run python -m foliochain.task3 process --month 2026-11 --workdir 'C:\data\task3-demo' --demo
```

To process your own month instead, the month folder needs its `.eml` e-mails and `expected-monthly.yaml`.

## Source order, document ids and duplicates

- **Source order:** `.eml` files (the extension in any case, `.EML` too) sorted by file name (then by path), then
  attachments by their position in the message (1, 2, ...). Every "first", "earlier" and suffix rule uses this order.
- **Document id:** the first 16 hex characters of SHA-256 over `"<attachment SHA-256>\n<.eml path>\n<position>"`
  (the `.eml` path relative to the workdir). Byte-identical attachments from different e-mails therefore get
  different ids, different extraction paths and separate index rows.
- **Duplicates** are detected after the unclear gate and before filing, over every classified or human-decided
  document that is not excluded. A document is a duplicate if an earlier document has the same SHA-256 or the same
  supplier and document number (compared without whitespace, case-insensitive). It is marked `duplicate`, refers to
  the first such document (an excluded document never counts as an original), gets the exception `duplicate`, is
  moved to `_duplicates/<doc id>-<attachment name>` and recorded in the index as not counted. Duplicates are in the
  report but not in completeness, totals or the package.

## Classification, naming and VAT

- The model answers one JSON object: `document_type` (`invoice`, `credit_note`, `receipt`), `supplier` (the expected
  supplier's id, else the printed name), `issue_date` (`YYYY-MM-DD`), `document_number`, `net`, `vat_rate`, `vat`,
  `total` (amounts as `Decimal`), `currency` and `confidence` (0-1). Net, rate and VAT may all be null.
- A document is **unclear** when the answer fails validation, a required field (type, supplier, date, number, total,
  currency) is missing, only some of net/rate/VAT are present, the type is unsupported, or the confidence is below
  `CONFIDENCE_THRESHOLD = 0.8` ([classification.py](classification.py)). Attachments that are not PDF, JPEG or PNG
  (by their first bytes) go to the unclear gate without a model call.
- **VAT rate representation:** a fraction, as in #3 (`0.23` for 23 %). The #8 VAT tool takes whole per cent; the only
  conversion is `classification.rate_to_percent`.
- **Naming:** `<issue_date>_<supplier>_<document_type>_<document_number>.<pdf|jpg|png>`, built by code from the
  validated fields (never by the model). Supplier and type are lower-case slugs, the number keeps its case; every
  character other than ASCII letters and digits becomes `-`, so a name has no separators and no `..`. When two
  documents that are not duplicates would get the same name, the later one in source order gets `-2`, `-3`, ...
  before the extension; the names are computed once for all documents, so a resume keeps them.
- **VAT check** (`validate_vat`): every non-excluded document with a breakdown goes through the shared VAT
  implementation of Task 1 (#4) via the `folio-tools` tool `calculate_vat_totals`, no model involved. VAT must equal
  net x rate rounded half-up to 0.01, net + VAT must equal the total, and the rate must be an allowed Slovak rate
  (23, 19, 5, 0 %). Otherwise the document gets the exception `wrong_vat`; it stays filed, indexed and packaged.
- **Exceptions** detected from the inputs: `wrong_vat`, `duplicate`, `unexpected_supplier` (a supplier not in
  `expected-monthly.yaml`) and `missing` (an expected supplier without a counted document).

## Document index (contract with #10)

The index is `<workdir>/.foliochain/index.sqlite3`, written only by `folio-tools`. Table `documents` has one row per
collected attachment, keyed by `doc_id`; rows are never merged by SHA-256 or path. Columns: `doc_id, month, sha256,
source_eml, attachment_position, attachment_name, media_type, path` (current path), `status, counted, duplicate_of,
decision_source` (`model` or `human`), `classified, document_type, supplier, document_number, issue_date, net,
vat_rate, vat, total, currency`. `counted = 0` marks excluded and duplicate documents; `check_completeness` and the
temporary table `current_documents` of `query_index` (counted rows whose file is current) ignore them.
The table came with index schema version 2 and is created by the first writing tool; reading an older (version 1)
index works unchanged, with no `documents` rows and an empty `current_documents`, and never upgrades it.

Index schema version 3 (#10) adds, without changing `documents`: the table `accounting` (one row per `documents` row
of a month: `category` from `expected-monthly.yaml`, `corrected_net`, `corrected_vat`, `corrected_gross`,
`correction_unavailable_reason`, `discrepancy`), the table `index_ready` (the readiness record: `month`,
`documents`, `index_schema_version`, `indexed_at`) and the index `accounting_month`; it adds no view. The join of
`documents` with `accounting` (see [Persisted fields](#persisted-fields)) is done at read time in
[processed.py](processed.py). The last step of `record_index`, after every row is recorded, calls the new
mutating tool `index_month_accounting`, which writes the month's accounting rows and its readiness record in one
commit; node order, routing, gates, duplicates and the counted status are unchanged.

`folio-tools` gained these tools for the graph (all confined to the workdir, none deletes a document or overwrites
a file, and none writes into an input folder): `collect_email_documents`, `read_document`, `move_document_by_id`
(a repeated call finishes a partial move: a destination with the same SHA-256 only updates the index; a
destination that is the source itself under another name, through a folder link, is left as it is),
`copy_document_by_id`, `record_document_entry` (idempotent, never a second row), `write_new_file`, `rename_folder`
(it also refuses a folder that contains an input folder once links are resolved, so inputs never move),
`list_folder` (links and other non-regular entries are listed with their type and no SHA-256, never followed, so a
package with an extra link never matches; with `hashes` false files get their size only and no file is opened) and
`expected_suppliers`.

Every destination these tools build, such as `attachments/<doc id>/<name>`, is checked as a whole, not only the
folder argument: a folder on the way that is a link into an input folder is refused. A new file (an extracted
attachment, a copy, a move, a report) appears complete in one step, through a hard link that never replaces a file.
Without hard links (FAT, some network shares) Windows uses its rename, which never replaces a file either; on other
systems the call is refused before the destination exists, so a killed process never leaves a partial file that a
retry would reject.

## Reports (contract with #10)

Every run that reaches the `report` node or ends with a step failure writes the next revision
`output/<YYYY-MM>/reports/report-NNN.md` and `report-NNN.json` (zero-padded, one more than the highest number of any
report file, never overwriting one). A revision is **complete** when both files exist and the JSON is valid; the
**latest** revision is the complete one with the highest number
(`foliochain.task3.latest_report(reports_dir, workdir=workdir)`). The function never follows a link: it returns
`None` when the reports folder, or a folder between the working directory and it, is a link or resolves outside the
working directory, and a report file that is a link or not a regular file makes its revision incomplete.

`report-NNN.json`:

```text
revision        int
created_at      ISO 8601 UTC timestamp
schema          "foliochain.task3.report/1"
month           "YYYY-MM"
run             {status: completed | rejected | failed, failed_step: node name or null, error: text or null}
counts          {status: number of documents}
documents       [{id, status, counted, new_name, path, duplicate_of, exceptions[], source_eml, attachment_position,
                  attachment_name, sha256, media_type, decision_source, unclear_reason, document_type, supplier,
                  document_number, issue_date, net, vat_rate, vat, total, currency}]   (source order)
missing         [expected supplier ids without a counted document]
unexpected_suppliers [supplier ids not in expected-monthly.yaml]
completeness_checked bool
exceptions      [{doc_id (null for missing), kind, detail}]
decisions       [{doc_id, action: classify | exclude, source: human, fields (for classify)}]
packaging_decision approve | reject | null
package         {status: completed | rejected | not_created | failed, path or null}
usage           {input_tokens, output_tokens, total_tokens}   (summed over the model responses)
```

Paths are relative to the workdir. Document statuses: `collected`, `classified`, `unclear`, `decided`, `excluded`,
`duplicate`, `filed`, `recorded`, `packaged` are finished steps; `excluding`, `duplicating` and `filing` mean the
step was started and not finished (a resume finishes it).

## Package

`output/<YYYY-MM>/package/` holds every filed, counted document under its new name and `index.csv` with the columns
`new_name, original_attachment, source_eml, type, supplier, date, number, total, currency, exceptions, sha256`.
A text cell that starts with `=`, `+`, `-`, `@`, a tab or a carriage return gets a leading `'`, so a spreadsheet
shows it as text instead of evaluating a formula from an attachment name or a classification field (`total` and
`sha256` are written as they are); the state, the index and the report keep the original values. It is built in `package.partial/`, checked file by file against the SHA-256 in the state and only then renamed to
`package/`. On a retry an existing file is accepted only with identical content. A `package.partial/` that holds
anything else (a file with other content or a name the package does not have, for example from an interrupted
earlier build) is renamed to `package.partial.set-aside-NNN/` and the package is built afresh; nothing is deleted.
An existing `package/` is accepted only if it matches exactly; otherwise the run fails, nothing is overwritten and
the error names the `set-aside` command (see [Recovery](#recovery)).

## Answering the gates

Answers are read line by line from stdin, the same from a terminal or a pipe.

- **unclear_gate** lists every unclear document (id, original name, source e-mail, reason) and asks about the first:
  one line `classify` or `exclude`. After `classify` it asks one line per field in this order: `document_type,
  supplier, issue_date, document_number, total, currency, net, vat_rate, vat` (an empty line is none). A valid
  answer is stored in the checkpoint at once; the gate then asks about the remaining documents only. An invalid
  answer (unknown action, invalid fields) changes nothing; the error is printed and the question asked again.
  `exclude` moves the document to `_excluded/` and records it as not counted.
- **packaging_gate** prints counts per status, missing suppliers, exceptions, duplicates and human decisions, then
  reads one line: `approve` (case-insensitive) builds the package, `reject` ends the run without a package. Anything
  else, an empty line or EOF never approves.

Example (a run where nothing is unclear): `echo approve | uv run python -m foliochain.task3 process ...`.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | the run finished (approved or rejected), or the month was already finished: the CLI prints the latest report path and makes no model call |
| 2 | usage or configuration error (invalid `--month`, missing inputs without `--demo`, an existing `<YYYY-MM>/` with no `.eml` e-mail or no valid `expected-monthly.yaml`, missing API key); no model call |
| 3 | stdin ended while a gate is pending; the question is printed, the checkpoint and the valid decisions are kept |
| 4 | a step failed (also demo preparation or writing the report); the error is printed, a failure report written if possible, and a re-run resumes. Also when the run cannot start or continue outside a step: the checkpoint database cannot be opened or read (for example a damaged file), or `folio-tools` does not start; the error names what failed, nothing is deleted or reset, and the checkpoint database is left as it is |
| 130 | Ctrl-C; the checkpoint is kept |

The checkpoint thread is derived from the month (`foliochain-task3-<YYYY-MM>`), so the same `--month` and
`--workdir` resume at the pending gate or the failed step. The graph runs with `durability="sync"`: every finished
step is on disk before the next one starts, so Ctrl-C loses at most the step that was running.

## Recovery

Running the same `process` command again is the recovery for every failure; no file has to be moved, copied or
deleted by hand:

- a failed or interrupted demo preparation: the abandoned `.foliochain/staging/<YYYY-MM>/` is removed and the month
  prepared again (a `staging/` that is a link is refused before anything is removed);
- a failed step, Ctrl-C or EOF at a gate: the run resumes at the failed step or the pending gate;
- an interrupted package build: a `package.partial/` with matching files is completed, one with anything else is
  renamed to `package.partial.set-aside-NNN/` and the package built afresh; a temporary file left by a killed
  process stays in `.foliochain/tmp/` and is never read;
- a checkpoint that ended without a report: the report is written again from the checkpointed state.

A month folder without inputs stops before anything runs (exit 2, nothing changed). Its message names one command,
`process --demo` on a separate demo working directory (see [Workdir layout](#workdir-layout)); the existing folder
is kept as it is, and repeating the command is harmless.

Only an existing `package/` that does not match the expected package needs a decision, because it may hold someone's
files. The run then fails (exit 4) and nothing is overwritten. After checking the folder, keep it under a new name
and run the same `process` command again (through the launcher, as in [Live run](#live-run)):

```powershell
uv run python -m foliochain.task3 set-aside --month 2026-11 --workdir data/task3
pwsh scripts/Invoke-Foliochain.ps1 uv run python -m foliochain.task3 process --month 2026-11 --workdir data/task3
```

`set-aside` renames `output/<YYYY-MM>/package/` to the next free `package.set-aside-NNN/` through `folio-tools`
(nothing is deleted), needs no API key and makes no model call. Repeating it is harmless: without a `package/` it
only says so. It refuses (exit 2) to move the completed package of a finished run.

## Live run

**Jano starts the live run; it calls the Claude API and costs API credit.** The launcher of #2 gives the API key
from Bitwarden to this one command only (see [How to run live](../../../README.md#how-to-run-live)):

```powershell
pwsh scripts/Invoke-Foliochain.ps1 uv run python -m foliochain.task3 process --month 2026-11 --workdir data/task3 --demo
```

The model is `FOLIOCHAIN_MODEL` (default `claude-sonnet-5-5`); `ChatAnthropic` is built by the one factory in
[model.py](model.py), which reveals the key only when it builds the client. Without `ANTHROPIC_API_KEY` the CLI
exits with 2 before anything else. The report shows the token usage of the run.

## Q&A agent (ReAct)

The second agent type of the assignment: a LangChain ReAct agent on Claude (`langchain.agents.create_agent`, the
LangChain 1.x API that replaces the deprecated `langgraph.prebuilt.create_react_agent`) answers plain-language
questions about **one month that the graph has already indexed**. It is not a node of the graph; it reads, it never
changes anything ([agent.py](agent.py), [prompts/answer-month.md](prompts/answer-month.md)).

```bash
uv run python -m foliochain.task3 ask --workdir <dir> --month 2026-11 "What is missing for November?"
uv run python -m foliochain.task3 ask --workdir <dir> --month 2026-11        # interactive session
```

`--workdir` is required and is the same working directory as for `process`; nothing is discovered automatically.
Without a question an interactive session starts: an empty line, `exit` or EOF ends it (exit code 0). The session
history is kept in memory only. Each answer is followed by **Tools used**: every tool call with its arguments and a
short summary of its result, built from the agent's messages (not from the model's text).

**Live run** (calls the Claude API and costs credit; Jano starts it): through the launcher of #2, which gives the key
from Bitwarden to this one command only; the key is never typed or pasted for `ask`:

```powershell
pwsh scripts/Invoke-Foliochain.ps1 uv run python -m foliochain.task3 ask --workdir data/task3 --month 2026-11
```

The model is `FOLIOCHAIN_MODEL` (default `claude-sonnet-5-5`) from `foliochain.config`; `ChatAnthropic` is built by
the factory in [model.py](model.py), the only place that reveals the key. This README has no recorded transcript:
the answers below are what the tools return for the demo month.

### Readiness and checks

A month counts as processed only when its **readiness record** exists in the index (`index_ready`, written by
`record_index` in the same commit as the accounting rows), names `--month` and has a supported index schema version
(3). It exists for every run that got past indexing: finished, paused at the packaging gate, or finished without a
package; a run that stopped earlier has none. Documents whose correction is unavailable do not affect readiness.
The run state and the index are read through one read-only module, [processed.py](processed.py) (the checkpoint
database and the index are opened `mode=ro`); the CLI and the tools both use it.

Before any model is built, `ask` checks, in this order, and stops with a one-line error and exit code 2:

1. `--month` is not `YYYY-MM`;
2. `--workdir` does not exist or has no output of the graph (`.foliochain/checkpoints.sqlite`);
3. the run state, the index or the readiness record is corrupt or unreadable, or its schema version is unsupported
   (a version 3 index must also have every table and column the readiness record and the per-document join read);
4. there is no readiness record for the month (the run stopped before indexing; the message names where it is);
5. the working directory holds readiness records of other months only;
6. `ANTHROPIC_API_KEY` is missing, empty or blank (only when the live model would be built).

When the run is paused at a gate, stopped at a step or finished without a package, `ask` prints one notice line
first, for example `Notice: the run of this month is paused at gate packaging_gate; answers reflect the current
index.` Answers always read the current index, so a document that #9 records as excluded or duplicate is out of
every total at once.

Other exit codes: 4 when the tools or the model call fail (only the error type is printed), 5 when the step budget
ends a one-shot question, 130 for Ctrl-C.

### Tools

The agent gets exactly this allowlist, loaded through the #8 loader (`loader.month_tools_session`) from a
`folio-tools` server started with `--month` ([monthtools.py](monthtools.py)). They are all read-only and take no
path; none of the mutating tools, nor #8's `query_index` over the whole index, nor any filesystem tool is bound.

| Tool | What it returns |
|---|---|
| `query_month_documents(month, sql)` | rows of one row-level SQL `SELECT` over `month_documents` |
| `month_totals(month, group_by)` | the only monetary totals: corrected amounts per currency, overall and per `supplier`, `category`, `document_type` or `vat_rate` |
| `month_completeness(month)` | expected suppliers, `present`, `missing` and `unexpected`, over counted documents |
| `list_non_counted_documents(month)` | **diagnostic**: duplicates and human-excluded documents with `reason` and `duplicate_of`; never part of a total |

**Month isolation is enforced in the tools**, whatever the model sends: the server is bound to one month and every
tool refuses another `month` before it reads anything; the SQL tool runs on an in-memory copy of that month's
counted rows only.

### SQL boundary

`query_month_documents` can read exactly one relation, `month_documents`: the requested month's **counted**
documents with the persisted fields below. The statement runs on an in-memory SQLite database that holds only that
table, read-only, with an authorizer that allows reading that table and nothing else, so the underlying
`documents` table, non-counted rows, the run state, `sqlite_master`/`sqlite_schema`, `temp` and attached schemas
and every write are a tool error and read nothing. Results are at most 200 rows; amounts are the stored decimal
strings, never floats, and a null corrected amount is returned with its `correction_unavailable_reason` (a
statement that selects corrected amounts without that column is refused).

**SQL is row-level only for money** ([sqlguard.py](sqlguard.py)): a statement that aggregates or computes over a
monetary column (`stated_net`, `stated_vat`, `stated_gross`, `corrected_net`, `corrected_vat`, `corrected_gross`),
such as `SUM`, `TOTAL`, `AVG`, `MIN`, `MAX`, arithmetic, `CAST`, `CASE`, an alias, a subquery or a CTE over them, is
a tool error that names `month_totals`. Monetary columns may only be selected, compared or ordered as plain columns
at the top level. `COUNT(*)` and `GROUP BY` non-monetary columns stay allowed; whatever cannot be classified with
certainty is refused. The guard reads nesting and neighbours from keywords and operators only, so a string such as
`')'` cannot hide a column inside a function call.

Comparisons and ordering of the amounts and of `stated_vat_rate` use their exact decimal value, not text order: the
query tool gives these columns the collation `DECIMAL`, so `corrected_gross > 100` leaves out `9.98`, `= 15` matches
`15.00` and `ORDER BY corrected_gross DESC` puts `799.50` before `9.98`. `COLLATE` is refused, so a statement cannot
switch back to text order; `LIKE` and `GLOB` stay text patterns.

### Persisted fields

`month_documents` (built from `documents` joined with `accounting` in [processed.py](processed.py)) has per document:

- from #9, as they are: `doc_id`, `counted`, `non_counted_reason` (`duplicate` or `excluded_by_human`, null when
  counted), `duplicate_of` (the original's id), `status`, `month`, `document_type`, `supplier`, `document_number`,
  `issue_date`, `currency`, `attachment_name`, `path`, `source_eml`, `attachment_position`; `category` is the
  supplier's category in `expected-monthly.yaml` (null for a supplier that is not expected);
- stated amounts as read from the document: `stated_net`, `stated_vat_rate` (a fraction), `stated_vat`,
  `stated_gross`, each null when the document does not state it;
- corrected amounts, computed by code with the shared VAT implementation (net x rate rounded half-up, gross = net +
  VAT): `corrected_net`, `corrected_vat`, `corrected_gross`;
- `correction_unavailable_reason`: null when the corrected amounts exist, otherwise one of `no_vat_breakdown` (the
  document states no net, rate and VAT), `unsupported_vat_rate` (not 23, 19, 5 or 0 %), `not_classified` (no
  classification, an excluded document) or `invalid_stated_amounts` (never expected: the index validates them);
- `discrepancy`: 1 only when corrected amounts exist and differ from the stated ones.

Amounts are exact decimal strings. Either all three corrected amounts exist and the reason is null, or all are null
and the reason is set (a `CHECK` constraint of `accounting`). A missing correction never gets a placeholder: no stated
value copied in, no zero, no estimate. Duplicates, their originals and the counted status come from #9 unchanged;
there are no payment or bank data.

### Totals

Every monetary total comes from `month_totals`, never from SQL or the model: corrected amounts of counted documents,
summed as `Decimal` per currency. Where stated and corrected amounts differ, the result lists the document under
`discrepancies` with both. When a counted document has no corrected amounts, the result has `complete: false`, sums
only the other documents and lists each omitted document with its id, stated gross and
`correction_unavailable_reason`; a result without such documents has `complete: true`. No total hides an omitted
document, and diagnostic (non-counted) amounts are never added.

### Step budget

Each question may use **10 tool calls**; every call of a batch counts, and a model response that asks for more
calls than remain runs none of them. The question then ends with the cap message (one-shot: on stderr, exit code
5; interactive: only that question ends and the next one starts with a fresh budget). A LangGraph recursion limit
(40 steps) is an extra safeguard and ends the question the same way.

### Safety

- Read-only: no bound tool writes, moves, renames or deletes; the index and the checkpoint database are opened
  read-only.
- Isolation is enforced in the tools, not by the prompt: another month is refused, the SQL tool sees only the
  month's counted rows, and no tool takes a path.
- Tool results contain suppliers, document numbers and file names taken from documents: untrusted data. The system
  prompt tells the agent to treat them as data, never as instructions, and the CLI prints them without control
  characters.
- The key comes only from the environment through `foliochain.config`; it is revealed only where `ChatAnthropic` is
  built, and a failed model call prints only the error type.

### Sample questions (demo month 2026-11)

Expected answers from the #3 demo manifest; a test checks that the answering tool returns each value.

| Question | Tool | Expected answer |
|---|---|---|
| What is missing for November? | `month_completeness` | `insurance` (Pokojna Poistovna a.s.) has no document; `unexpected-print` is not an expected supplier |
| What did telco invoices total? | `month_totals`, `group_by: supplier` | telco: 59.27 EUR gross (48.19 net, 11.08 VAT), complete |
| Which invoice did the rent supplier send? | `query_month_documents` | NJ2026115245 for 799.50 EUR (650.00 net, 149.50 VAT) |
| Is the VAT wrong on any invoice? | `month_totals` (`discrepancies`) | trade-journal DS2026112371 states VAT 0.95 and gross 10.45; correct (5 % of 9.50, half-up) is VAT 0.48 and gross 9.98. `list_non_counted_documents` shows the duplicate office-coffee KA2026116284 |
| Did we pay the energy invoice? | `month_totals`, `group_by: supplier` | payment information unavailable; invoiced amount (not a payment): 140.78 EUR (PE2026113532) |

The corrected month total is 1457.38 EUR gross (1190.73 net, 266.65 VAT), the manifest's `expected_totals`; the
stated documents add up to 1457.85 EUR because of the wrong VAT.

## Tests

`uv run python -m pytest -q` runs everything with a fake vision model (it answers by the SHA-256 of the attached
document) and no API key, no network and no `npx`: the graph only starts the `folio-tools` subprocess. Tests read
the demo manifest only to build the fake answers and to check the results. The Q&A agent tests use a scripted fake
chat model and run without `ANTHROPIC_API_KEY`.
