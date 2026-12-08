# Task 3: monthly processing graph (LangGraph)

One command processes one accounting month as a LangGraph `StateGraph`: it collects the documents attached to the
month's e-mails, classifies them with Claude vision, sets duplicates aside, renames and files the documents, records
them in the document index, checks VAT and completeness and builds a package. It stops at two human gates, and
after a gate, Ctrl-C or a failure the same command continues where it stopped.

```bash
uv run python -m foliochain.task3 process --month 2026-11 --workdir <dir> [--demo]
```

This is the **custom workflow** agent type of the assignment (folio's orchestrator rebuilt as a graph); the ReAct
agent for questions about the month is #10. Its tools are **MCP tools**: every file and index operation goes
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
| `filesystem` MCP (sandboxed) | the same sandbox in `folio-tools`: confined to the workdir, no delete tool, no overwriting; the official filesystem server is loaded read-only for the Q&A agent (#10) |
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

## Tests

`uv run python -m pytest -q` runs everything with a fake vision model (it answers by the SHA-256 of the attached
document) and no API key, no network and no `npx`: the graph only starts the `folio-tools` subprocess. Tests read
the demo manifest only to build the fake answers and to check the results.
